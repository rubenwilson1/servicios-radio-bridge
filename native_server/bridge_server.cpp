#include "bridge_server.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstring>
#include <functional>
#include <random>

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

namespace srb {

namespace {
constexpr std::size_t kLineLimit = 4096;
constexpr double kHandshakeTimeout = 10.0;
constexpr unsigned kPendingPollMs = 250;
constexpr std::size_t kPumpBlock = 65536;
constexpr std::size_t kMaxPending = 1024;

std::string random_conn_id() {
    return random_hex(16);
}

bool valid_room(const std::string& room) {
    if (room.size() < 16 || room.size() > 128) return false;
    return std::all_of(room.begin(), room.end(), [](unsigned char ch) {
        return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
               (ch >= '0' && ch <= '9') || ch == '_' || ch == '-';
    });
}
} // namespace

BridgeServer::BridgeServer(std::string state_dir, Credentials* credentials)
    : state_dir_(std::move(state_dir)), credentials_(credentials) {}

BridgeServer::~BridgeServer() { stop(); }

bool BridgeServer::start(const std::string& host, unsigned port,
                         const std::string& certificate, const std::string& key) {
    if (listener_ >= 0) return false;
    context_ = make_server_context(certificate, key);
    if (!context_) {
        log_line("ERROR", "No se pudo cargar el certificado del puente: " + certificate);
        return false;
    }
    const std::string node = host.empty() ? "0.0.0.0" : host;
    addrinfo hints {};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    addrinfo* addresses = nullptr;
    if (getaddrinfo(node.c_str(), std::to_string(port).c_str(), &hints, &addresses) != 0) return false;
    int listener = -1;
    for (addrinfo* it = addresses; it; it = it->ai_next) {
        listener = socket(it->ai_family, it->ai_socktype, it->ai_protocol);
        if (listener < 0) continue;
        int one = 1;
        setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (bind(listener, it->ai_addr, static_cast<socklen_t>(it->ai_addrlen)) == 0 &&
            ::listen(listener, 128) == 0) {
            bound_port_ = port;
            if (port == 0) {
                sockaddr_storage actual {};
                socklen_t length = sizeof(actual);
                if (getsockname(listener, reinterpret_cast<sockaddr*>(&actual), &length) == 0) {
                    if (actual.ss_family == AF_INET)
                        bound_port_ = ntohs(reinterpret_cast<sockaddr_in*>(&actual)->sin_port);
                    else if (actual.ss_family == AF_INET6)
                        bound_port_ = ntohs(reinterpret_cast<sockaddr_in6*>(&actual)->sin6_port);
                }
            }
            break;
        }
        close_fd(listener);
        listener = -1;
    }
    freeaddrinfo(addresses);
    if (listener < 0) {
        log_line("ERROR", "El puente no pudo escuchar en " + node + ":" + std::to_string(port));
        return false;
    }
    listener_ = listener;
    stopping_ = false;
    accept_thread_ = std::thread([this] { accept_loop(); });
    log_line("INFO", "Puente escuchando en " + node + ":" + std::to_string(bound_port_.load()));
    return true;
}

void BridgeServer::stop() {
    stopping_ = true;
    const int listener = listener_;
    listener_ = -1;
    if (listener >= 0) {
        ::shutdown(listener, SHUT_RDWR);
        close_fd(listener);
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        for (auto& item : pending_) {
            item.second->abandoned = true;
            item.second->ready.notify_all();
        }
    }
    // Cierra las conexiones vivas para despertar los bombeos bloqueados.
    std::vector<Conn*> conns;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        conns.assign(open_conns_.begin(), open_conns_.end());
    }
    for (Conn* conn : conns) conn->shutdown();
    if (accept_thread_.joinable()) accept_thread_.join();
    if (context_) {
        SSL_CTX_free(context_);
        context_ = nullptr;
    }
}

Json BridgeServer::snapshot() {
    std::lock_guard<std::mutex> lock(mutex_);
    Json out = Json::make_object();
    Json conns = Json::make_array();
    for (const auto& item : active_) {
        const ConnectionStats& stats = item.second;
        Json entry = Json::make_object();
        entry.set("id", Json::make_str(stats.id));
        entry.set("started", Json::make_num(stats.started));
        entry.set("sent_bytes", Json::make_int(static_cast<std::int64_t>(stats.sent_bytes)));
        entry.set("received_bytes", Json::make_int(static_cast<std::int64_t>(stats.received_bytes)));
        conns.push(entry);
    }
    out.set("connections", conns);
    out.set("pending", Json::make_int(static_cast<std::int64_t>(pending_.size())));
    out.set("total_bytes", Json::make_int(static_cast<std::int64_t>(total_bytes_.load())));
    return out;
}

void BridgeServer::disconnect(const std::string& id) {
    std::lock_guard<std::mutex> lock(mutex_);
    const auto found = active_conns_.find(id);
    if (found == active_conns_.end()) return;
    if (found->second.first) found->second.first->shutdown();
    if (found->second.second) found->second.second->shutdown();
}

void BridgeServer::accept_loop() {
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
        apply_keepalive(client);
        std::thread([this, client] { handle(client); }).detach();
    }
}

void BridgeServer::handle(int fd) {
    const std::string peer = ip_to_string([&] {
        sockaddr_storage address {};
        socklen_t length = sizeof(address);
        getpeername(fd, reinterpret_cast<sockaddr*>(&address), &length);
        return address;
    }());
    if (!state_dir_.empty() && ip_block::is_blocked(state_dir_, peer)) {
        close_fd(fd);
        return;
    }
    std::unique_ptr<Conn> conn = tls_conn(fd, context_, kHandshakeTimeout);
    if (!conn) return; // tls_conn ya cierra el fd al fallar
    {
        std::lock_guard<std::mutex> lock(mutex_);
        open_conns_.push_back(conn.get());
    }
    handle_paired(*conn.release()) ? void() : void();
}

// Devuelve true si la conexión quedó emparejada (run_pair se hace cargo).
bool BridgeServer::handle_paired(Conn& raw) {
    // Envolvemos en unique_ptr con un deleter que también la quita del seguimiento.
    std::unique_ptr<Conn> conn(&raw);
    auto untrack = [&] {
        std::lock_guard<std::mutex> lock(mutex_);
        open_conns_.erase(std::remove(open_conns_.begin(), open_conns_.end(), &raw),
                          open_conns_.end());
    };
    struct Guard {
        std::function<void()> fn;
        ~Guard() { fn(); }
    } guard{untrack};

    const std::string peer = conn->peer_ip();
    std::string line;
    if (!read_line(*conn, line, kLineLimit)) return false;
    Json request;
    try {
        request = Json::parse(line);
    } catch (const JsonError&) {
        return false;
    }
    const std::string user = request.get_str("user");
    const std::string password = request.get_str("password");
    const std::string room = request.get_str("room");
    const std::string role = request.get_str("role");
    if (user.empty() || password.empty()) return false;
    if (!credentials_->authorize_user(user, password)) {
        ip_block::record_failure(state_dir_, peer);
        return false;
    }
    if (!valid_room(room) || (role != "send" && role != "receive")) return false;

    const auto key = std::make_pair(room, role);
    const auto opposite = std::make_pair(room, role == "send" ? "receive" : "send");

    std::shared_ptr<PendingEntry> opposite_entry;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        auto found = pending_.find(opposite);
        if (found != pending_.end() && !found->second->abandoned) {
            opposite_entry = found->second;
            pending_.erase(found);
        }
    }

    if (opposite_entry) {
        std::unique_ptr<Conn> other;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            opposite_entry->paired = true;
            other = std::move(opposite_entry->conn);
        }
        opposite_entry->ready.notify_all();
        guard.fn = [] {}; // run_pair hace el untrack de ambas
        run_pair(std::move(conn), std::move(other), role == "send");
        return true;
    }

    auto entry = std::make_shared<PendingEntry>();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (pending_.count(key) || pending_.size() >= kMaxPending) return false;
        entry->conn = std::move(conn);
        pending_[key] = entry;
    }
    bool paired = false;
    {
        std::unique_lock<std::mutex> lock(mutex_);
        while (!entry->paired && !entry->abandoned && !stopping_.load()) {
            entry->ready.wait_for(lock, std::chrono::milliseconds(kPendingPollMs));
            if (!entry->paired && entry->conn && entry->conn->peer_gone()) {
                entry->abandoned = true;
                break;
            }
        }
        paired = entry->paired;
        if (!paired) {
            pending_.erase(key);
            conn = std::move(entry->conn); // se cierra al salir
        }
    }
    return paired;
}

void BridgeServer::run_pair(std::unique_ptr<Conn> a, std::unique_ptr<Conn> b, bool a_is_send) {
    a->set_timeout(0);
    b->set_timeout(0);

    auto stats = std::make_shared<ConnectionStats>();
    stats->id = random_conn_id();
    stats->started = now_seconds();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        active_[stats->id] = *stats;
        active_conns_[stats->id] = {a.get(), b.get()};
    }

    static const char ok_line[] = "OK\n";
    if (!a->send_all(ok_line, 3) || !b->send_all(ok_line, 3)) {
        std::lock_guard<std::mutex> lock(mutex_);
        active_.erase(stats->id);
        active_conns_.erase(stats->id);
        open_conns_.erase(std::remove(open_conns_.begin(), open_conns_.end(), a.get()), open_conns_.end());
        open_conns_.erase(std::remove(open_conns_.begin(), open_conns_.end(), b.get()), open_conns_.end());
        return;
    }

    std::atomic<bool> done{false};
    auto forward = [this, stats, &done](Conn* from, Conn* to, bool sent_direction) {
        char block[kPumpBlock];
        while (!done.load()) {
            const long got = from->recv(block, sizeof(block));
            if (got <= 0) break;
            if (!to->send_all(block, static_cast<std::size_t>(got))) break;
            total_bytes_ += static_cast<std::uint64_t>(got);
            std::lock_guard<std::mutex> lock(mutex_);
            auto it = active_.find(stats->id);
            if (it != active_.end()) {
                if (sent_direction) it->second.sent_bytes += static_cast<std::uint64_t>(got);
                else it->second.received_bytes += static_cast<std::uint64_t>(got);
            }
        }
        done.store(true);
        to->shutdown();
        from->shutdown();
    };

    std::thread pump_a(forward, a.get(), b.get(), a_is_send);
    std::thread pump_b(forward, b.get(), a.get(), !a_is_send);
    pump_a.join();
    pump_b.join();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        active_.erase(stats->id);
        active_conns_.erase(stats->id);
        open_conns_.erase(std::remove(open_conns_.begin(), open_conns_.end(), a.get()), open_conns_.end());
        open_conns_.erase(std::remove(open_conns_.begin(), open_conns_.end(), b.get()), open_conns_.end());
    }
}

} // namespace srb
