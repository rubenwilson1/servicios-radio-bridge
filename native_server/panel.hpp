// Panel web de administración (puerto de webpanel/): HTTPS con sesiones,
// CSRF, 2FA TOTP, códigos de recuperación y límites de intentos.
#pragma once
#include <atomic>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "json.hpp"
#include "store.hpp"
#include "tls.hpp"
#include "util.hpp"

namespace srb {

struct PanelResponse {
    int status = 200;
    std::vector<std::pair<std::string, std::string>> headers;
    std::string body;
};

class Panel {
  public:
    explicit Panel(std::string root);

    PanelResponse handle(const std::string& method, const std::string& target,
                         const std::map<std::string, std::string>& headers,
                         const std::string& body, const std::string& client_ip);

  private:
    struct Session {
        std::string user;
        bool full = false;
        double created = 0;
        double seen = 0;
        std::string csrf;
        std::string ip;
    };

    // ---- sesiones en memoria (security.Sessions)
    std::string session_create(const std::string& user, bool full);
    bool session_get(const std::string& token, bool full, Session& out);
    void session_destroy(const std::string& token);
    void session_destroy_user(const std::string& user);

    // ---- utilidades
    PanelResponse respond(int status, const std::string& html, const std::string& nonce,
                          const std::vector<std::pair<std::string, std::string>>& extra = {});
    PanelResponse redirect(const std::string& location, const std::string& nonce,
                           const std::vector<std::pair<std::string, std::string>>& extra = {});
    std::pair<std::string, std::string> cookie_header(const std::string& token, bool clear = false);
    std::string token_of(const std::map<std::string, std::string>& headers);
    bool same_origin(const std::map<std::string, std::string>& headers);
    std::map<std::string, std::string> parse_form(const std::string& body);
    PanelResponse locked(const std::string& nonce, const std::string& key_ip,
                         const std::string& key_user,
                         const std::string& render_title, const std::string& render_csrf);

    // ---- rutas
    PanelResponse login(const std::string& method, const std::map<std::string, std::string>& data,
                        const std::string& nonce, const std::string& ip, const std::string& token);
    PanelResponse login_2fa(const std::string& method, const std::map<std::string, std::string>& data,
                            const std::string& nonce, const std::string& ip, const std::string& token);
    PanelResponse route(const std::string& method, const std::string& path,
                        const std::map<std::string, std::string>& query,
                        const std::map<std::string, std::string>& data, const std::string& nonce,
                        const Session& session, const std::string& token);
    PanelResponse post(const std::string& path, const std::map<std::string, std::string>& data,
                       const std::string& nonce, const Session& session, const std::string& token);
    PanelResponse block_add(const std::map<std::string, std::string>& data, const std::string& nonce,
                            const Session& session);

    // ---- estado del sistema (state.py)
    Json connections();                    // status.json + antigüedad, o Null
    std::string service_status();
    void service_action(const std::string& action);  // lanza
    std::vector<std::pair<std::string, std::string>> cert_paths();

    std::string root_;
    AdminStore admin_;
    Credentials credentials_;

    std::mutex sessions_mutex_;
    std::map<std::string, Session> sessions_;
    RateLimiter ip_limit_;
    RateLimiter user_limit_;
    Json dummy_password_;                  // registro ficticio para igualar tiempos
};

// Servidor HTTPS del panel (serve() de webpanel/app.py).
class PanelServer {
  public:
    PanelServer(Panel* panel, std::string host, unsigned port,
                const std::string& certificate, const std::string& key);
    ~PanelServer();
    bool start();
    void stop();
    void run();   // start + espera a stop

  private:
    void accept_loop();
    void serve(int fd);

    Panel* panel_;
    std::string host_;
    unsigned port_;
    SSL_CTX* context_ = nullptr;
    std::atomic<bool> stopping_{false};
    int listener_ = -1;
    std::thread accept_thread_;
};

} // namespace srb
