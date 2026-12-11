// Distribución HTTP de audiencia (puerto de remote_bridge_http_*.py):
// oyente dual TLS/plano, túnel de origen inverso con tramas, registro de
// sesiones, servicio de oyentes con metadatos ICY, dominios, certificados
// con recarga en caliente y renovación ACME con lego externo.
#pragma once
#include <array>
#include <atomic>
#include <condition_variable>
#include <deque>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "json.hpp"
#include "store.hpp"
#include "tls.hpp"
#include "util.hpp"

namespace srb {

// Tramas del túnel: cabecera !BI (tipo, tamaño), CONTROL=1 JSON, AUDIO=2
// con nombre de mount prefijado (uint16 + nombre) dentro de la carga.
class TunnelFrames {
  public:
    static constexpr unsigned char CONTROL = 1;
    static constexpr unsigned char AUDIO = 2;

    explicit TunnelFrames(Conn& conn) : conn_(conn) {}

    void send_control(const Json& message);                 // objeto JSON
    void send_audio(const std::string& mount, const std::string& data);
    // Devuelve tipo en kind; control -> message, audio -> mount+data. false = cerrado/error.
    bool receive(unsigned char& kind, Json& message, std::string& mount, std::string& data);

  private:
    void send(unsigned char kind, const std::string& payload, const std::string& name);

    Conn& conn_;
    std::mutex write_mutex_;
};

class OriginSession;

class Listener {
  public:
    explicit Listener(std::string mount);

    std::string mount;
    std::string id;
    void push(const std::string& chunk);     // cola llena -> cierra (como Python)
    // Espera un trozo hasta timeout_s; false si no hay (revisar closed()).
    bool take(std::string& chunk, double timeout_s);
    bool closed() const { return closed_.load(); }
    void close();

  private:
    std::mutex mutex_;
    std::condition_variable ready_;
    std::deque<std::string> queue_;
    std::atomic<bool> closed_{false};
    static constexpr std::size_t kMaxQueue = 80;
};

class OriginSession : public std::enable_shared_from_this<OriginSession> {
  public:
    OriginSession(std::string username, TunnelFrames* frames);

    std::string username;

    // authorize() del Python: pregunta al origen y registra al oyente si 200.
    // Devuelve el mensaje de respuesta; listener queda en *out si fue admitido.
    Json authorize(const std::string& mount, const Json& headers, bool secure, bool head,
                   std::shared_ptr<Listener>* out, double timeout_s = 10.0);
    void release(const std::shared_ptr<Listener>& listener);

    void broadcast(const std::string& mount, const std::string& chunk);
    void authorization_result(const Json& message);
    void metadata(const std::string& mount, const std::string& title);
    std::string title(const std::string& mount);
    void record_sent(const std::string& mount, std::uint64_t size);

    Json statistics();
    bool closed() const { return closed_.load(); }
    void close();

  private:
    struct PendingReply {
        std::mutex mutex;
        std::condition_variable ready;
        Json message;
        bool arrived = false;
    };

    void record_rate(const std::string& mount, int direction, std::uint64_t size);
    std::pair<double, double> rates(const std::string& mount);

    TunnelFrames* frames_;                   // propiedad del hilo del túnel
    std::mutex mutex_;
    std::atomic<bool> closed_{false};
    std::map<std::string, std::shared_ptr<Listener>> audience_;
    std::map<std::string, std::shared_ptr<PendingReply>> pending_;
    std::map<std::string, std::string> titles_;
    std::map<std::string, std::pair<std::uint64_t, std::uint64_t>> traffic_;
    std::map<std::string, std::deque<std::array<double, 3>>> rate_buckets_;
    double started_;
};

class OriginRegistry {
  public:
    void register_session(const std::shared_ptr<OriginSession>& session);  // lanza si duplicado
    std::shared_ptr<OriginSession> get(const std::string& username);
    void remove(const std::shared_ptr<OriginSession>& session);
    Json statistics();

  private:
    std::mutex mutex_;
    std::map<std::string, std::shared_ptr<OriginSession>> sessions_;
};

class DistributionService {
  public:
    DistributionService(std::string state_dir, Credentials* credentials, Json config);
    ~DistributionService();

    void start();
    void stop();
    unsigned port() const { return port_; }

  private:
    void accept_loop();
    void serve(int fd);
    void handle(Conn& conn, bool secure, bool internal);
    void receive_origin(Conn& conn, bool secure);
    void serve_audience(Conn& conn, bool secure);
    void watch_loop();        // dominios + estadísticas cada 2 s
    void certwatch_loop();    // recarga de certificados cada 30 s
    void acme_loop();         // renovaciones con lego

    Json current_distribution() const;    // sección distribution del config.json
    std::pair<std::vector<CertEntry>, std::string> certificate_config() const;
    void reload_certificates();

    std::string state_dir_;
    Credentials* credentials_;
    Json config_;
    std::string host_;
    unsigned port_ = 8000;

    std::map<std::string, std::string> domains_;  // host -> usuario asignado
    mutable std::mutex domains_mutex_;

    OriginRegistry registry_;
    CertRegistry certificates_;
    SSL_CTX* tunnel_context_ = nullptr;   // contexto interno srb-distribution.internal

    std::atomic<bool> stopping_{false};
    int listener_ = -1;
    std::thread accept_thread_;
    std::thread watch_thread_;
    std::thread certwatch_thread_;
    std::thread acme_thread_;

    std::mutex clients_mutex_;
    std::vector<Conn*> clients_;
};

} // namespace srb
