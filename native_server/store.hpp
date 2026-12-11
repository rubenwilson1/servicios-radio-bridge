// Almacenes de estado del servidor nativo, con los mismos archivos y formatos
// que el servicio Python: clients.json, panel-admin.json y blocked-ips.json.
#pragma once
#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

#include "json.hpp"

namespace srb {

// clients.json: {nombre: {salt, password_digest, enabled, distribution}}
class Credentials {
  public:
    explicit Credentials(std::string root);

    Json read();  // objeto completo (vacío si no existe)
    void save(const Json& data);

    // authorize_user del Python: PBKDF2-HMAC-SHA256, 600000 iteraciones.
    bool authorize_user(const std::string& name, const std::string& password);
    bool authorize_distribution(const std::string& name, const std::string& password);
    void put_user(const std::string& name, const std::string& password);   // crea o cambia contraseña
    void set_enabled(const std::string& name, bool enabled);
    void set_distribution(const std::string& name, bool enabled);
    void remove(const std::string& name);

    const std::string& path() const { return path_; }
    const std::string& root() const { return root_; }

  private:
    std::string root_;
    std::string path_;
    std::mutex mutex_;
};

// panel-admin.json: un único administrador (scrypt + TOTP + recuperación).
class AdminStore {
  public:
    explicit AdminStore(std::string root);
    Json read();             // Null si no existe
    void write(const Json& data);

    // hash_password/verify_password de security.py (scrypt N=32768 r=8 p=1).
    static Json hash_password(const std::string& password);  // lanza std::invalid_argument
    static bool verify_password(const std::string& password, const Json& record);

    static std::string new_totp_secret();                    // base32 de 20 B
    // Códigos de recuperación: (en claro para mostrar una vez, registros con hash).
    static std::pair<std::vector<std::string>, Json> new_recovery_codes(int count = 8);
    // Quita el código usado; devuelve false si no estaba.
    static bool consume_recovery(Json& admin, const std::string& code);
    static std::string normalize_recovery(std::string code);

    const std::string& path() const { return path_; }

  private:
    std::string root_;
    std::string path_;
};

// blocked-ips.json, compartido por panel, puente y distribución.
namespace ip_block {

std::string normalize(const std::string& text);            // IP o CIDR canónica; lanza
Json entries(const std::string& root);                     // lista (sin caducadas)
bool is_blocked(const std::string& root, const std::string& ip);
void add(const std::string& root, const std::string& ip, const std::string& reason,
         double seconds = 0);                              // seconds=0 -> sin caducidad
void remove(const std::string& root, const std::string& ip);
// Cuenta un fallo de autenticación; bloquea 24 h tras 10 fallos en 10 min.
// Devuelve true si acaba de bloquear. Ignora loopback, como el Python.
bool record_failure(const std::string& root, const std::string& ip);
// true si la IP dada cae dentro de la red/IP del bloqueo (panel: no bloquear la propia).
bool is_blocked_root_check(const std::string& block, const std::string& ip);
void clear_failures_for_test();

} // namespace ip_block

// Bloqueo creciente por clave del panel: 5 fallos -> 1, 5, 15 minutos.
class RateLimiter {
  public:
    int retry_after(const std::string& key);
    void failure(const std::string& key);
    void success(const std::string& key);

  private:
    struct Entry { int fails = 0; int level = 0; double until = 0; };
    std::mutex mutex_;
    std::vector<std::pair<std::string, Entry>> state_;
};

} // namespace srb
