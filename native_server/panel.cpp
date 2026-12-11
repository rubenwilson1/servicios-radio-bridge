#include "panel.hpp"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <sstream>
#include <stdexcept>

#include <arpa/inet.h>
#include <netdb.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

#include "crypto.hpp"
#include "panel_pages.hpp"

namespace srb {

namespace {
constexpr double kIdleTtl = 900;
constexpr double kAbsoluteTtl = 8 * 3600;
constexpr double kPendingTtl = 300;
constexpr std::size_t kMaxBody = 16384;
const std::string kCookie = "__Host-srb_session";

// systemctl is-active / acciones con sudo -n (como state.py).
std::pair<int, std::string> run_capture(const std::string& command, double timeout_s) {
    const std::string full = command + " 2>/dev/null";
    FILE* pipe = popen(full.c_str(), "r");
    if (!pipe) return {-1, ""};
    std::string out;
    char buffer[512];
    const double deadline = now_monotonic() + timeout_s;
    while (now_monotonic() < deadline) {
        if (fgets(buffer, sizeof(buffer), pipe)) out += buffer;
        else break;
    }
    const int status = pclose(pipe);
    return {WIFEXITED(status) ? WEXITSTATUS(status) : -1, out};
}

// Analiza la cabecera Cookie buscando la de sesión.
std::string cookie_value(const std::string& header, const std::string& name) {
    std::size_t start = 0;
    while (start <= header.size()) {
        const std::size_t end = header.find(';', start);
        const std::string piece = trim(header.substr(start, end == std::string::npos ? end : end - start));
        const std::size_t eq = piece.find('=');
        if (eq != std::string::npos && trim(piece.substr(0, eq)) == name)
            return trim(piece.substr(eq + 1));
        if (end == std::string::npos) break;
        start = end + 1;
    }
    return "";
}

std::map<std::string, std::string> parse_query(const std::string& query) {
    std::map<std::string, std::string> out;
    std::size_t start = 0;
    while (start <= query.size()) {
        const std::size_t end = query.find('&', start);
        const std::string piece = query.substr(start, end == std::string::npos ? end : end - start);
        if (!piece.empty()) {
            const std::size_t eq = piece.find('=');
            bool ok = true;
            const std::string key = url_decode(eq == std::string::npos ? piece : piece.substr(0, eq), ok);
            const std::string value = eq == std::string::npos ? "" : url_decode(piece.substr(eq + 1), ok);
            if (ok && !out.count(key)) out[key] = value;
        }
        if (end == std::string::npos) break;
        start = end + 1;
    }
    return out;
}
} // namespace

Panel::Panel(std::string root)
    : root_(std::move(root)), admin_(root_), credentials_(root_) {
    dummy_password_ = AdminStore::hash_password("contraseña-ficticia-no-valida");
}

// ---------------------------------------------------------------------------
// Sesiones
// ---------------------------------------------------------------------------
std::string Panel::session_create(const std::string& user, bool full) {
    const std::string token = random_token(32);
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    Session session;
    session.user = user;
    session.full = full;
    session.created = session.seen = now_monotonic();
    session.csrf = random_token(24);
    sessions_[token] = session;
    return token;
}

bool Panel::session_get(const std::string& token, bool full, Session& out) {
    if (token.empty()) return false;
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    const auto found = sessions_.find(token);
    if (found == sessions_.end()) return false;
    Session& session = found->second;
    const double now = now_monotonic();
    const double ttl = session.full ? kIdleTtl : kPendingTtl;
    if (now - session.seen > ttl || now - session.created > kAbsoluteTtl) {
        sessions_.erase(found);
        return false;
    }
    if (session.full != full) return false;
    session.seen = now;
    out = session;
    return true;
}

void Panel::session_destroy(const std::string& token) {
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    sessions_.erase(token);
}

void Panel::session_destroy_user(const std::string& user) {
    std::lock_guard<std::mutex> lock(sessions_mutex_);
    for (auto it = sessions_.begin(); it != sessions_.end();) {
        if (it->second.user == user) it = sessions_.erase(it);
        else ++it;
    }
}

// ---------------------------------------------------------------------------
// Utilidades HTTP
// ---------------------------------------------------------------------------
PanelResponse Panel::respond(int status, const std::string& html, const std::string& nonce,
                             const std::vector<std::pair<std::string, std::string>>& extra) {
    PanelResponse out;
    out.status = status;
    out.headers = {
        {"Content-Type", "text/html; charset=utf-8"},
        {"Cache-Control", "no-store"},
        {"X-Content-Type-Options", "nosniff"},
        {"X-Frame-Options", "DENY"},
        {"Referrer-Policy", "no-referrer"},
        {"Strict-Transport-Security", "max-age=31536000"},
        {"Content-Security-Policy", "default-src 'none'; style-src 'nonce-" + nonce +
                                    "'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"},
    };
    out.headers.insert(out.headers.end(), extra.begin(), extra.end());
    out.body = html;
    return out;
}

PanelResponse Panel::redirect(const std::string& location, const std::string& nonce,
                              const std::vector<std::pair<std::string, std::string>>& extra) {
    PanelResponse out = respond(303, "", nonce, extra);
    out.headers.emplace_back("Location", location);
    return out;
}

std::pair<std::string, std::string> Panel::cookie_header(const std::string& token, bool clear) {
    std::string value = kCookie + "=" + (clear ? "" : token) + "; Path=/; HttpOnly; Secure; SameSite=Strict";
    if (clear) value += "; Max-Age=0";
    return {"Set-Cookie", value};
}

std::string Panel::token_of(const std::map<std::string, std::string>& headers) {
    const auto found = headers.find("cookie");
    if (found == headers.end()) return "";
    return cookie_value(found->second, kCookie);
}

bool Panel::same_origin(const std::map<std::string, std::string>& headers) {
    const auto origin = headers.find("origin");
    if (origin == headers.end()) return true;
    // netloc del origen == cabecera Host
    std::string netloc = origin->second;
    const std::size_t scheme = netloc.find("://");
    if (scheme != std::string::npos) netloc = netloc.substr(scheme + 3);
    const std::size_t slash = netloc.find('/');
    if (slash != std::string::npos) netloc = netloc.substr(0, slash);
    const auto host = headers.find("host");
    return host != headers.end() && netloc == host->second;
}

std::map<std::string, std::string> Panel::parse_form(const std::string& body) {
    std::map<std::string, std::string> out;
    std::size_t start = 0;
    int fields = 0;
    while (start <= body.size() && fields < 20) {
        const std::size_t end = body.find('&', start);
        const std::string piece = body.substr(start, end == std::string::npos ? end : end - start);
        if (!piece.empty()) {
            const std::size_t eq = piece.find('=');
            bool ok = true;
            const std::string key = url_decode(eq == std::string::npos ? piece : piece.substr(0, eq), ok);
            std::string value = eq == std::string::npos ? "" : url_decode(piece.substr(eq + 1), ok);
            if (ok && value.size() <= 1024) {
                out[key] = value;
                ++fields;
            }
        }
        if (end == std::string::npos) break;
        start = end + 1;
    }
    return out;
}

PanelResponse Panel::locked(const std::string& nonce, const std::string& key_ip,
                            const std::string& key_user, const std::string& render_title,
                            const std::string& render_csrf) {
    const int wait = std::max(ip_limit_.retry_after(key_ip), user_limit_.retry_after(key_user));
    PanelResponse out;
    if (!wait) {
        out.status = 0;
        return out;
    }
    if (render_title == "login") {
        out = respond(429, pages::login_page(nonce, "Demasiados intentos. Espera " +
                                                      std::to_string(wait) + " segundos."),
                      nonce, {{"Retry-After", std::to_string(wait)}});
    } else {
        out = respond(429, pages::totp_page(nonce, render_csrf, "Demasiados intentos. Espera " +
                                                                 std::to_string(wait) + " segundos."),
                      nonce, {{"Retry-After", std::to_string(wait)}});
    }
    return out;
}

// ---------------------------------------------------------------------------
// Punto de entrada
// ---------------------------------------------------------------------------
PanelResponse Panel::handle(const std::string& method, const std::string& target,
                            const std::map<std::string, std::string>& headers,
                            const std::string& body, const std::string& client_ip) {
    const std::string nonce = random_token(12);
    if (ip_block::is_blocked(root_, client_ip)) {
        PanelResponse out;
        out.status = 403;
        out.headers = {{"Content-Type", "text/plain; charset=utf-8"}, {"Cache-Control", "no-store"}};
        out.body = "Acceso denegado\n";
        return out;
    }
    std::string path = target;
    std::map<std::string, std::string> query;
    const std::size_t qmark = target.find('?');
    if (qmark != std::string::npos) {
        path = target.substr(0, qmark);
        query = parse_query(target.substr(qmark + 1));
    }
    if (method != "GET" && method != "POST")
        return respond(405, pages::error_page(nonce, "Método no permitido", "Método no permitido."), nonce);
    if (method == "POST" && !same_origin(headers))
        return respond(403, pages::error_page(nonce, "Prohibido", "Origen no permitido."), nonce);
    const auto data = method == "POST" ? parse_form(body) : std::map<std::string, std::string>{};
    const std::string token = token_of(headers);
    try {
        if (path == "/login") return login(method, data, nonce, client_ip, token);
        if (path == "/login/2fa") return login_2fa(method, data, nonce, client_ip, token);
        Session session;
        if (!session_get(token, true, session)) return redirect("/login", nonce);
        if (method == "POST") {
            const auto csrf = data.find("csrf");
            if (csrf == data.end() || !const_time_eq(csrf->second, session.csrf))
                return respond(403, pages::error_page(nonce, "Prohibido",
                                                      "Formulario caducado. Vuelve a cargar la página."),
                               nonce);
        }
        return route(method, path, query, data, nonce, session, token);
    } catch (const std::exception& error) {
        log_line("ERROR", std::string("Error interno del panel: ") + error.what());
        return respond(500, pages::error_page(nonce, "Error", "Error interno del panel."), nonce);
    }
}

// ---------------------------------------------------------------------------
// Inicio de sesión
// ---------------------------------------------------------------------------
PanelResponse Panel::login(const std::string& method, const std::map<std::string, std::string>& data,
                           const std::string& nonce, const std::string& ip, const std::string& token) {
    (void)token;
    if (method == "GET") return respond(200, pages::login_page(nonce), nonce);
    const Json admin = admin_.read();
    std::string name;
    if (const auto it = data.find("user"); it != data.end()) name = it->second.substr(0, 128);
    const std::string key_ip = "ip:" + ip;
    const std::string key_user = "user:" + to_lower(name);
    PanelResponse blocked = locked(nonce, key_ip, key_user, "login", "");
    if (blocked.status) return blocked;
    std::string password;
    if (const auto it = data.find("password"); it != data.end()) password = it->second;
    const Json record = admin.is_object() ? admin.get("password") : dummy_password_;
    const bool valid = AdminStore::verify_password(password, record);
    if (!(admin.is_object() && valid && name == admin.get_str("user"))) {
        ip_limit_.failure(key_ip);
        user_limit_.failure(key_user);
        ip_block::record_failure(root_, ip);
        return respond(401, pages::login_page(nonce, "Usuario o contraseña incorrectos."), nonce);
    }
    const std::string pending = session_create(name, false);
    return redirect("/login/2fa", nonce, {cookie_header(pending)});
}

PanelResponse Panel::login_2fa(const std::string& method, const std::map<std::string, std::string>& data,
                               const std::string& nonce, const std::string& ip, const std::string& token) {
    Session session;
    Json admin = admin_.read();
    if (!session_get(token, false, session) || !admin.is_object()) return redirect("/login", nonce);
    if (method == "GET") return respond(200, pages::totp_page(nonce, session.csrf), nonce);
    const auto csrf = data.find("csrf");
    if (csrf == data.end() || !const_time_eq(csrf->second, session.csrf))
        return respond(403, pages::error_page(nonce, "Prohibido", "Formulario caducado."), nonce);
    const std::string key_ip = "ip:" + ip;
    const std::string key_user = "totp:" + to_lower(admin.get_str("user"));
    PanelResponse blocked = locked(nonce, key_ip, key_user, "totp", session.csrf);
    if (blocked.status) return blocked;
    std::string code;
    if (const auto it = data.find("code"); it != data.end()) code = trim(it->second);
    Json totp = admin.get("totp");
    const long long accepted = totp_verify(totp.get_str("secret"), code, totp.get_int("last_counter"));
    bool ok = false;
    if (accepted >= 0) {
        totp.set("last_counter", Json::make_int(accepted));
        admin.set("totp", totp);
        ok = true;
    } else if (AdminStore::consume_recovery(admin, code)) {
        ok = true;
    }
    if (!ok) {
        ip_limit_.failure(key_ip);
        user_limit_.failure(key_user);
        ip_block::record_failure(root_, ip);
        return respond(401, pages::totp_page(nonce, session.csrf, "Código incorrecto."), nonce);
    }
    admin_.write(admin);
    ip_limit_.success(key_ip);
    user_limit_.success(key_user);
    user_limit_.success("user:" + to_lower(admin.get_str("user")));
    session_destroy(token);
    const std::string full = session_create(admin.get_str("user"), true);
    {
        std::lock_guard<std::mutex> lock(sessions_mutex_);
        sessions_[full].ip = ip;
    }
    log_line("INFO", "Inicio de sesión correcto desde " + ip);
    return redirect("/", nonce, {cookie_header(full)});
}

// ---------------------------------------------------------------------------
// Estado del sistema
// ---------------------------------------------------------------------------
Json Panel::connections() {
    const std::string path = path_join(root_, "status.json");
    bool ok = false;
    const std::string text = read_file(path, &ok);
    if (!ok) return Json();
    Json data;
    try {
        data = Json::parse(text);
    } catch (const JsonError&) {
        return Json();
    }
    const std::int64_t mtime_ns = file_mtime_ns(path);
    data.set("age", Json::make_int(std::max<std::int64_t>(
                        0, static_cast<std::int64_t>(now_seconds() - mtime_ns / 1000000000.0))));
    return data;
}

void Panel::service_action(const std::string& action) {
    if (action != "start" && action != "stop" && action != "restart")
        throw std::invalid_argument("Acción no permitida");
    const auto result = run_capture("sudo -n systemctl " + action + " serviciosradiobridge", 60);
    if (result.first != 0) throw std::runtime_error("systemctl devolvió un error");
}

std::string Panel::service_status() {
    const auto result = run_capture("systemctl is-active serviciosradiobridge", 10);
    if (result.first < 0) return "no disponible";
    const std::string clean = trim(result.second);
    return clean.empty() ? "desconocido" : clean;
}

std::vector<std::pair<std::string, std::string>> Panel::cert_paths() {
    const Json config = Json::parse_file(path_join(root_, "config.json"), Json::make_object());
    return {
        {"Certificado del puente",
         config.get_str("certificate").empty() ? path_join(root_, "remote-cert.pem")
                                               : config.get_str("certificate")},
        {"Certificado del panel", path_join(root_, "panel-cert.pem")},
    };
}

// ---------------------------------------------------------------------------
// Rutas autenticadas
// ---------------------------------------------------------------------------
PanelResponse Panel::route(const std::string& method, const std::string& path,
                           const std::map<std::string, std::string>& query,
                           const std::map<std::string, std::string>& data, const std::string& nonce,
                           const Session& session, const std::string& token) {
    std::string flash;
    if (const auto it = query.find("m"); it != query.end()) flash = it->second;
    if (method == "POST" && path == "/logout") {
        session_destroy(token);
        return redirect("/login", nonce, {cookie_header("", true)});
    }
    if (method == "GET") {
        if (path == "/") {
            std::vector<std::pair<std::string, CertInfo>> certs;
            for (const auto& item : cert_paths()) {
                CertInfo info;
                if (certificate_info(item.second, info)) certs.emplace_back(item.first, info);
            }
            return respond(200, pages::dashboard(nonce, session.user, session.csrf, service_status(),
                                                 connections(),
                                                 static_cast<std::int64_t>(credentials_.read().object.size()),
                                                 flash, certs),
                           nonce);
        }
        if (path == "/connections")
            return respond(200, pages::connections_page(nonce, session.user, session.csrf,
                                                        connections(), flash),
                           nonce);
        if (path == "/users")
            return respond(200, pages::users_page(nonce, session.user, session.csrf,
                                                  credentials_.read(), flash),
                           nonce);
        if (path == "/users/delete") {
            std::string name;
            if (const auto it = query.find("name"); it != query.end()) name = it->second;
            if (!credentials_.read().has(name)) return redirect("/users", nonce);
            return respond(200, pages::delete_page(nonce, session.user, session.csrf, name), nonce);
        }
        if (path == "/service")
            return respond(200, pages::service_page(nonce, session.user, session.csrf,
                                                    service_status(), flash),
                           nonce);
        if (path == "/certificate")
            return respond(200, pages::certificate_page(nonce, session.user, session.csrf, cert_paths()),
                           nonce);
        if (path == "/blocked")
            return respond(200, pages::blocked_page(nonce, session.user, session.csrf,
                                                    ip_block::entries(root_), flash),
                           nonce);
        if (path == "/security") {
            const Json admin = admin_.read();
            return respond(200, pages::security_page(nonce, session.user, session.csrf,
                                                     static_cast<std::int64_t>(
                                                         admin.get("recovery").array.size()),
                                                     flash),
                           nonce);
        }
        return respond(404, pages::error_page(nonce, "No encontrado", "Página no encontrada."), nonce);
    }
    return post(path, data, nonce, session, token);
}

PanelResponse Panel::block_add(const std::map<std::string, std::string>& data, const std::string& nonce,
                               const Session& session) {
    auto fail = [&](const std::string& text) {
        return respond(400, pages::blocked_page(nonce, session.user, session.csrf,
                                                ip_block::entries(root_), "", text),
                       nonce);
    };
    std::string ip;
    try {
        ip = ip_block::normalize(data.count("ip") ? data.at("ip") : "");
    } catch (const std::invalid_argument&) {
        return fail("Dirección IP o red no válida. Ejemplos: 203.0.113.5 o 203.0.113.0/24.");
    }
    static const std::map<std::string, double> durations = {
        {"1h", 3600}, {"24h", 86400}, {"7d", 7.0 * 86400}, {"forever", 0},
    };
    const std::string duration = data.count("duration") ? data.at("duration") : "24h";
    if (!durations.count(duration)) return fail("Duración no válida.");
    if (!session.ip.empty() && ip_block::is_blocked_root_check(ip, session.ip))
        return fail("No puedes bloquear la dirección desde la que estás conectado.");
    std::string reason = "manual: " + (data.count("reason") ? data.at("reason") : "");
    ip_block::add(root_, ip, reason.substr(0, 80), durations.at(duration));
    log_line("INFO", "IP bloqueada manualmente: " + ip);
    return redirect("/blocked?m=blocked", nonce);
}

PanelResponse Panel::post(const std::string& path, const std::map<std::string, std::string>& data,
                          const std::string& nonce, const Session& session, const std::string& token) {
    (void)token;
    auto field = [&](const std::string& name) -> std::string {
        const auto found = data.find(name);
        return found == data.end() ? "" : found->second;
    };
    if (path == "/connections/disconnect") {
        const std::string id = field("id");
        bool valid = id.size() == 32;
        for (char ch : id)
            if (!std::isxdigit(static_cast<unsigned char>(ch))) valid = false;
        if (valid) {
            const std::string folder = path_join(root_, "disconnect");
            make_dirs(folder);
            write_file(path_join(folder, id + ".request"), "");
        }
        return redirect(valid ? "/connections?m=disconnect" : "/connections", nonce);
    }
    if (path == "/users/create") {
        const std::string name = trim(field("name"));
        const std::string password = field("password");
        std::string error;
        bool bad_chars = false;
        for (unsigned char ch : name)
            if (ch < 32) bad_chars = true;
        if (name.empty() || name.size() > 128 || bad_chars) error = "Nombre de usuario no válido.";
        else if (password.size() < 10) error = "La contraseña debe tener al menos 10 caracteres.";
        if (!error.empty())
            return respond(400, pages::users_page(nonce, session.user, session.csrf,
                                                  credentials_.read(), "", error),
                           nonce);
        credentials_.put_user(name, password);
        log_line("INFO", "Usuario de emisor guardado: " + name);
        return redirect("/users?m=created", nonce);
    }
    if (path == "/users/update") {
        const std::string name = field("name");
        const std::string action = field("action");
        const Json users = credentials_.read();
        if (users.has(name) && action == "toggle")
            credentials_.set_enabled(name, !users.get(name).get_bool("enabled"));
        else if (users.has(name) && action == "distribution")
            credentials_.set_distribution(name, !users.get(name).get_bool("distribution"));
        return redirect("/users?m=updated", nonce);
    }
    if (path == "/users/delete") {
        const Json users = credentials_.read();
        if (users.has(field("name"))) {
            credentials_.remove(field("name"));
            log_line("INFO", "Usuario de emisor eliminado: " + field("name"));
        }
        return redirect("/users?m=deleted", nonce);
    }
    if (path == "/service") {
        try {
            service_action(field("action"));
        } catch (const std::exception& error) {
            return respond(500, pages::service_page(nonce, session.user, session.csrf, service_status(),
                                                    "", error.what()),
                           nonce);
        }
        return redirect("/service?m=service", nonce);
    }
    if (path == "/blocked/add") return block_add(data, nonce, session);
    if (path == "/blocked/remove") {
        try {
            ip_block::remove(root_, field("ip"));
        } catch (...) {}
        return redirect("/blocked?m=unblocked", nonce);
    }
    if (path == "/security/password") {
        Json admin = admin_.read();
        if (!AdminStore::verify_password(field("current"), admin.get("password")))
            return respond(400, pages::security_page(nonce, session.user, session.csrf,
                                                     static_cast<std::int64_t>(
                                                         admin.get("recovery").array.size()),
                                                     "", "Contraseña actual incorrecta."),
                           nonce);
        try {
            admin.set("password", AdminStore::hash_password(field("new")));
        } catch (const std::invalid_argument& error) {
            return respond(400, pages::security_page(nonce, session.user, session.csrf,
                                                     static_cast<std::int64_t>(
                                                         admin.get("recovery").array.size()),
                                                     "", error.what()),
                           nonce);
        }
        admin_.write(admin);
        session_destroy_user(admin.get_str("user"));
        return redirect("/login?m=password", nonce, {cookie_header("", true)});
    }
    if (path == "/security/codes") {
        Json admin = admin_.read();
        Json totp = admin.get("totp");
        const long long accepted = totp_verify(totp.get_str("secret"), field("code"),
                                               totp.get_int("last_counter"));
        if (accepted < 0)
            return respond(400, pages::security_page(nonce, session.user, session.csrf,
                                                     static_cast<std::int64_t>(
                                                         admin.get("recovery").array.size()),
                                                     "", "Código incorrecto."),
                           nonce);
        const auto codes = AdminStore::new_recovery_codes();
        totp.set("last_counter", Json::make_int(accepted));
        admin.set("totp", totp);
        admin.set("recovery", codes.second);
        admin_.write(admin);
        return respond(200, pages::security_page(nonce, session.user, session.csrf,
                                                 static_cast<std::int64_t>(codes.second.array.size()),
                                                 "codes", "", codes.first),
                       nonce);
    }
    return respond(404, pages::error_page(nonce, "No encontrado", "Página no encontrada."), nonce);
}

} // namespace srb

namespace srb {

// ---------------------------------------------------------------------------
// PanelServer: HTTPS con un hilo por conexión (ThreadingMixIn del Python).
// ---------------------------------------------------------------------------
PanelServer::PanelServer(Panel* panel, std::string host, unsigned port,
                         const std::string& certificate, const std::string& key)
    : panel_(panel), host_(std::move(host)), port_(port) {
    context_ = make_server_context(certificate, key);
}

PanelServer::~PanelServer() { stop(); }

bool PanelServer::start() {
    if (!context_) return false;
    addrinfo hints {};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    addrinfo* addresses = nullptr;
    if (getaddrinfo(host_.c_str(), std::to_string(port_).c_str(), &hints, &addresses) != 0) return false;
    int listener = -1;
    for (addrinfo* it = addresses; it; it = it->ai_next) {
        listener = socket(it->ai_family, it->ai_socktype, it->ai_protocol);
        if (listener < 0) continue;
        int one = 1;
        setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (bind(listener, it->ai_addr, static_cast<socklen_t>(it->ai_addrlen)) == 0 &&
            ::listen(listener, 32) == 0)
            break;
        close_fd(listener);
        listener = -1;
    }
    freeaddrinfo(addresses);
    if (listener < 0) return false;
    listener_ = listener;
    stopping_ = false;
    accept_thread_ = std::thread([this] { accept_loop(); });
    if (host_ != "127.0.0.1" && host_ != "::1" && host_ != "localhost")
        log_line("WARNING", "El panel escucha en " + host_ + ", no solo en local. Usa cortafuegos o VPN.");
    return true;
}

void PanelServer::stop() {
    stopping_ = true;
    const int listener = listener_;
    listener_ = -1;
    if (listener >= 0) {
        ::shutdown(listener, SHUT_RDWR);
        close_fd(listener);
    }
    if (accept_thread_.joinable()) accept_thread_.join();
    if (context_) {
        SSL_CTX_free(context_);
        context_ = nullptr;
    }
}

void PanelServer::run() {
    if (!start()) throw std::runtime_error("El panel no pudo escuchar en " + host_ + ":" +
                                           std::to_string(port_));
    log_line("INFO", "Panel en https://" + host_ + ":" + std::to_string(port_));
    while (!stopping_.load()) std::this_thread::sleep_for(std::chrono::milliseconds(250));
}

void PanelServer::accept_loop() {
    const int listener = listener_;
    while (!stopping_.load()) {
        sockaddr_storage address {};
        socklen_t length = sizeof(address);
        const int client = accept(listener, reinterpret_cast<sockaddr*>(&address), &length);
        if (client < 0) {
            if (stopping_.load()) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
            continue;
        }
        std::thread([this, client] { serve(client); }).detach();
    }
}

void PanelServer::serve(int fd) {
    std::unique_ptr<Conn> conn = tls_conn(fd, context_, 15.0);
    if (!conn) return;
    const std::string client_ip = conn->peer_ip();
    try {
        // Petición HTTP mínima: línea + cabeceras + cuerpo por Content-Length.
        std::string data;
        while (data.find("\r\n\r\n") == std::string::npos) {
            if (data.size() > 32768) return;
            char buffer[4096];
            const long got = conn->recv(buffer, sizeof(buffer));
            if (got == -2) return; // 15 s de margen, como timeout=15 del Python
            if (got <= 0) return;
            data.append(buffer, static_cast<std::size_t>(got));
        }
        const std::size_t split = data.find("\r\n\r\n");
        const std::string head = data.substr(0, split);
        std::string rest = data.substr(split + 4);

        std::vector<std::string> lines;
        std::size_t start = 0;
        for (;;) {
            const std::size_t end = head.find("\r\n", start);
            lines.push_back(head.substr(start, end == std::string::npos ? end : end - start));
            if (end == std::string::npos) break;
            start = end + 2;
        }
        if (lines.empty()) return;
        std::istringstream request_line(lines[0]);
        std::string method, target, version;
        request_line >> method >> target >> version;
        if (method.empty() || target.empty()) return;

        std::map<std::string, std::string> headers;
        for (std::size_t i = 1; i < lines.size(); ++i) {
            const std::size_t colon = lines[i].find(':');
            if (colon == std::string::npos) continue;
            headers[to_lower(trim(lines[i].substr(0, colon)))] = trim(lines[i].substr(colon + 1));
        }
        std::size_t length = 0;
        if (method == "POST" && headers.count("content-length")) {
            try {
                length = static_cast<std::size_t>(std::stoul(headers["content-length"]));
            } catch (const std::exception&) {
                length = 0;
            }
        }
        if (length > kMaxBody) {
            const std::string too_large =
                "HTTP/1.1 413 Content Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
            conn->send_all(too_large.data(), too_large.size());
            return;
        }
        while (rest.size() < length) {
            char buffer[8192];
            const long got = conn->recv(buffer, std::min(sizeof(buffer), length - rest.size()));
            if (got == -2) continue;
            if (got <= 0) return;
            rest.append(buffer, static_cast<std::size_t>(got));
        }
        const PanelResponse response = panel_->handle(method, target, headers,
                                                      rest.substr(0, length), client_ip);
        static const std::map<int, std::string> reasons = {
            {200, "OK"},           {303, "See Other"}, {400, "Bad Request"},
            {401, "Unauthorized"}, {403, "Forbidden"}, {404, "Not Found"},
            {405, "Method Not Allowed"}, {413, "Content Too Large"}, {429, "Too Many Requests"},
            {500, "Internal Server Error"},
        };
        std::string reason = "OK";
        const auto found = reasons.find(response.status);
        if (found != reasons.end()) reason = found->second;
        std::string out = "HTTP/1.1 " + std::to_string(response.status) + " " + reason + "\r\n";
        out += "Server: SRBPanel\r\n";
        for (const auto& header : response.headers)
            out += header.first + ": " + header.second + "\r\n";
        out += "Content-Length: " + std::to_string(response.body.size()) + "\r\nConnection: close\r\n\r\n";
        out += response.body;
        conn->send_all(out.data(), out.size());
    } catch (...) {
        // conexión cerrada
    }
    conn->close();
}

} // namespace srb
