// Servicios Radio Bridge nativo para Linux: puente TLS + distribución HTTP +
// panel web, sin Python. Reemplaza remote_bridge_linux.py y webpanel.
//
// Uso:
//   srbbridge service          puente y distribución (como remote_bridge_service)
//   srbbridge panel            panel web (como python -m webpanel run)
//   srbbridge setup            crea el administrador del panel
//   srbbridge reset-password   cambia contraseña, TOTP y códigos
//   srbbridge block IP         bloquea una IP o red (CIDR)
//   srbbridge unblock IP       la desbloquea
//   srbbridge blocked          lista las bloqueadas
//
// Estado en SRB_STATE_DIR (por defecto /var/lib/serviciosradiobridge).
#include <atomic>
#include <cstdio>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>

#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>
#include <dirent.h>
#include <termios.h>
#include <cstdlib>
#include <memory>

#include "bridge_server.hpp"
#include "crypto.hpp"
#include "distribution.hpp"
#include "panel.hpp"
#include "store.hpp"
#include "tls.hpp"
#include "util.hpp"

namespace {

std::string state_root() {
    const char* env = std::getenv("SRB_STATE_DIR");
    return env && *env ? env : "/var/lib/serviciosradiobridge";
}

std::atomic<bool> g_stop{false};

void on_signal(int) { g_stop = true; }

std::string read_password(const std::string& prompt) {
    // Como getpass: sin eco si hay terminal; por tubería lee una línea.
    std::fprintf(stderr, "%s", prompt.c_str());
    std::fflush(stderr);
    std::string out;
    if (isatty(STDIN_FILENO)) {
        struct termios old {};
        if (tcgetattr(STDIN_FILENO, &old) == 0) {
            struct termios hidden = old;
            hidden.c_lflag &= ~ECHO;
            tcsetattr(STDIN_FILENO, TCSAFLUSH, &hidden);
            std::getline(std::cin, out);
            tcsetattr(STDIN_FILENO, TCSAFLUSH, &old);
            std::fprintf(stderr, "\n");
            return out;
        }
    }
    std::getline(std::cin, out);
    return out;
}

int cmd_setup(const std::string& root, bool reset) {
    srb::AdminStore store(root);
    if (store.read().is_object() && !reset) {
        std::fprintf(stderr, "Ya existe un administrador. Usa reset-password para cambiarlo.\n");
        return 1;
    }
    std::fprintf(stderr, "Usuario del panel [admin]: ");
    std::string name;
    std::getline(std::cin, name);
    name = srb::trim(name);
    if (name.empty()) name = "admin";
    srb::Json record;
    std::string password;
    for (;;) {
        password = read_password("Contraseña (mínimo 12 caracteres): ");
        try {
            record = srb::AdminStore::hash_password(password);
        } catch (const std::invalid_argument& error) {
            std::fprintf(stderr, "%s\n", error.what());
            continue;
        }
        if (read_password("Repite la contraseña: ") == password) break;
        std::fprintf(stderr, "No coinciden.\n");
    }
    const std::string secret = srb::AdminStore::new_totp_secret();
    const auto codes = srb::AdminStore::new_recovery_codes();
    srb::Json admin = srb::Json::make_object();
    admin.set("user", srb::Json::make_str(name));
    admin.set("password", record);
    srb::Json totp = srb::Json::make_object();
    totp.set("secret", srb::Json::make_str(secret));
    totp.set("last_counter", srb::Json::make_int(0));
    admin.set("totp", totp);
    admin.set("recovery", codes.second);
    store.write(admin);

    std::printf("\nSecreto TOTP (escríbelo en tu aplicación de autenticación):\n%s\n", secret.c_str());
    std::printf("\nEnlace otpauth:\notpauth://totp/Servicios%%20Radio%%20Bridge:%s?secret=%s"
                "&issuer=Servicios%%20Radio%%20Bridge&algorithm=SHA1&digits=6&period=30\n",
                name.c_str(), secret.c_str());
    std::printf("\nCódigos de recuperación, de un solo uso. Guárdalos ahora; no se vuelven a mostrar:\n");
    for (const std::string& code : codes.first) std::printf("  %s\n", code.c_str());
    return 0;
}

int cmd_service(const std::string& root) {
    srb::make_dirs(root);
    srb::log_open(root);
    srb::Credentials credentials(root);
    const srb::Json config = srb::Json::parse_file(srb::path_join(root, "config.json"),
                                                   srb::Json::make_object());
    const std::string host = config.get_str("host", "0.0.0.0");
    const unsigned port = static_cast<unsigned>(config.get_int("port", 8766));
    const std::string cert = config.get_str("certificate").empty()
                                 ? srb::path_join(root, "remote-cert.pem")
                                 : config.get_str("certificate");
    const std::string key = config.get_str("key").empty()
                                ? srb::path_join(root, "remote-key.pem")
                                : config.get_str("key");

    srb::BridgeServer bridge(root, &credentials);
    // Identidad TLS autofirmada si falta, como ensure_identity del Python.
    if (!srb::file_exists(cert) || !srb::file_exists(key)) {
        char hostname[256] = "localhost";
        if (gethostname(hostname, sizeof(hostname) - 1) != 0)
            std::strcpy(hostname, "localhost");
        hostname[sizeof(hostname) - 1] = '\0';
        if (!srb::make_self_signed(cert, key, hostname)) {
            srb::log_line("ERROR", "No se pudo crear la identidad TLS del puente");
            return 1;
        }
        srb::log_line("INFO", "Creada identidad TLS autofirmada del puente");
    }
    if (!bridge.start(host, port, cert, key)) return 1;
    srb::log_line("INFO", "Servidor puente iniciado");

    std::unique_ptr<srb::DistributionService> distribution;
    std::string distribution_binding;

    auto sync_distribution = [&] {
        const srb::Json current = srb::Json::parse_file(srb::path_join(root, "config.json"),
                                                        srb::Json::make_object());
        const srb::Json& dist = current.get("distribution");
        const srb::Json empty = srb::Json::make_object();
        const srb::Json& section = dist.is_object() ? dist : empty;
        std::string desired;
        if (section.get_bool("enabled"))
            desired = section.get_str("host", "0.0.0.0") + ":" +
                      std::to_string(section.get_int("port", 8000));
        if (desired == distribution_binding) return;
        distribution.reset();
        distribution_binding.clear();
        if (!desired.empty()) {
            try {
                auto candidate = std::make_unique<srb::DistributionService>(root, &credentials, section);
                candidate->start();
                distribution = std::move(candidate);
                distribution_binding = desired;
            } catch (const std::exception& error) {
                srb::log_line("ERROR", std::string("No se pudo iniciar la distribución HTTP: ") +
                                           error.what());
            }
        }
    };

    try {
        sync_distribution();
    } catch (const std::exception& error) {
        srb::log_line("ERROR", std::string("No se pudo iniciar la distribución HTTP: ") + error.what());
    }

    // Bucle de publicación: estado, desconexiones y distribución cada 2 s.
    const std::string requests_dir = srb::path_join(root, "disconnect");
    while (!g_stop.load()) {
        try {
            srb::make_dirs(requests_dir);
            // Procesa las solicitudes de desconexión del panel.
            if (DIR* dir = opendir(requests_dir.c_str())) {
                while (dirent* entry = readdir(dir)) {
                    const std::string filename = entry->d_name;
                    if (filename.size() != 40 ||
                        filename.compare(32, 8, ".request") != 0)
                        continue;
                    const std::string ident = filename.substr(0, 32);
                    bool valid = true;
                    for (char ch : ident)
                        if (!std::isxdigit(static_cast<unsigned char>(ch))) valid = false;
                    if (valid) bridge.disconnect(ident);
                    ::unlink(srb::path_join(requests_dir, filename).c_str());
                }
                closedir(dir);
            }
            srb::atomic_write(srb::path_join(root, "status.json"), bridge.snapshot().dump());
        } catch (const std::exception& error) {
            srb::log_line("ERROR", std::string("Error al publicar estado del puente: ") + error.what());
        }
        try {
            sync_distribution();
        } catch (const std::exception& error) {
            srb::log_line("ERROR", std::string("Error actualizando distribución HTTP: ") + error.what());
        }
        for (int i = 0; i < 8 && !g_stop.load(); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
    }

    distribution.reset();
    bridge.stop();
    ::unlink(srb::path_join(root, "status.json").c_str());
    srb::log_line("INFO", "Servidor puente detenido");
    return 0;
}

int cmd_panel(const std::string& root) {
    srb::make_dirs(root);
    srb::log_open(root);
    srb::AdminStore store(root);
    if (!store.read().is_object()) {
        std::fprintf(stderr, "Falta el administrador. Ejecuta primero: srbbridge setup\n");
        return 1;
    }
    const srb::Json config = srb::Json::parse_file(srb::path_join(root, "panel-config.json"),
                                                   srb::Json::make_object());
    const char* env_host = std::getenv("SRB_PANEL_HOST");
    const char* env_port = std::getenv("SRB_PANEL_PORT");
    const std::string host = env_host && *env_host ? env_host
                             : !config.get_str("host").empty() ? config.get_str("host") : "127.0.0.1";
    const unsigned port = static_cast<unsigned>(
        env_port && *env_port ? std::atoi(env_port) : config.get_int("port", 2000));
    const std::string cert = config.get_str("certificate").empty()
                                 ? srb::path_join(root, "panel-cert.pem")
                                 : config.get_str("certificate");
    const std::string key = config.get_str("key").empty()
                                ? srb::path_join(root, "panel-key.pem")
                                : config.get_str("key");
    if (!srb::file_exists(cert) || !srb::file_exists(key)) {
        if (!srb::make_self_signed(cert, key, "localhost")) {
            std::fprintf(stderr, "No se pudo crear el certificado autofirmado del panel\n");
            return 1;
        }
        std::fprintf(stderr, "Creado certificado autofirmado en %s\n", cert.c_str());
    }
    srb::Panel panel(root);
    srb::PanelServer server(&panel, host, port, cert, key);
    std::thread runner([&] {
        try {
            server.run();
        } catch (const std::exception& error) {
            srb::log_line("ERROR", error.what());
            g_stop = true;
        }
    });
    while (!g_stop.load()) std::this_thread::sleep_for(std::chrono::milliseconds(250));
    server.stop();
    if (runner.joinable()) runner.join();
    return 0;
}

} // namespace

int main(int argc, char** argv) {
    const std::string command = argc > 1 ? argv[1] : "run";
    const std::string root = state_root();
    setenv("SRB_STATE_DIR", root.c_str(), 0);
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGPIPE, SIG_IGN);

    try {
        if (command == "service" || command == "run") return cmd_service(root);
        if (command == "panel") return cmd_panel(root);
        if (command == "setup") return cmd_setup(root, false);
        if (command == "reset-password") return cmd_setup(root, true);
        if (command == "block" && argc == 3) {
            srb::ip_block::add(root, argv[2], "manual: línea de comandos", 0);
            std::printf("Bloqueada: %s\n", srb::ip_block::normalize(argv[2]).c_str());
            return 0;
        }
        if (command == "unblock" && argc == 3) {
            srb::ip_block::remove(root, argv[2]);
            return 0;
        }
        if (command == "blocked") {
            for (const srb::Json& item : srb::ip_block::entries(root).array)
                std::printf("%s %s\n", item.get_str("ip").c_str(), item.get_str("reason").c_str());
            return 0;
        }
    } catch (const std::invalid_argument& error) {
        std::fprintf(stderr, "%s\n", error.what());
        return 2;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "Error: %s\n", error.what());
        return 1;
    }
    std::fprintf(stderr,
                 "Uso: srbbridge service|panel|setup|reset-password|block IP|unblock IP|blocked\n");
    return 2;
}
