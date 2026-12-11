// Puente de emparejamiento con TLS (puerto de remote_bridge.py +
// remote_bridge_service.py): una línea JSON de autenticación, emparejamiento
// por sala send/receive y bombeo bidireccional transparente.
#pragma once
#include <atomic>
#include <condition_variable>
#include <functional>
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

class BridgeServer {
  public:
    BridgeServer(std::string state_dir, Credentials* credentials);
    ~BridgeServer();

    // host/port del config; cert/key del TLS (remote-cert.pem por defecto).
    bool start(const std::string& host, unsigned port,
               const std::string& certificate, const std::string& key);
    void stop();
    unsigned bound_port() const { return bound_port_.load(); }

    Json snapshot();                       // formato status.json del Python
    void disconnect(const std::string& id); // cierra una conexión emparejada

  private:
    struct ConnectionStats {
        std::string id;
        double started = 0;
        std::uint64_t sent_bytes = 0;
        std::uint64_t received_bytes = 0;
    };
    struct PendingEntry {
        std::unique_ptr<Conn> conn;        // propiedad del hilo que espera
        bool paired = false;
        bool abandoned = false;
        std::condition_variable ready;
    };

    void accept_loop();
    void handle(int fd);
    bool handle_paired(Conn& conn);
    void run_pair(std::unique_ptr<Conn> a, std::unique_ptr<Conn> b, bool a_is_send);

    std::string state_dir_;
    Credentials* credentials_;
    std::atomic<bool> stopping_{false};
    int listener_ = -1;
    std::atomic<unsigned> bound_port_{0};
    std::thread accept_thread_;
    SSL_CTX* context_ = nullptr;

    std::mutex mutex_;
    std::map<std::pair<std::string, std::string>, std::shared_ptr<PendingEntry>> pending_;
    std::map<std::string, ConnectionStats> active_;
    std::map<std::string, std::pair<Conn*, Conn*>> active_conns_;
    std::vector<Conn*> open_conns_;
    std::atomic<std::uint64_t> total_bytes_{0};
};

} // namespace srb
