// Servicios Radio Bridge: native tunnel-pairing core (Phase 1).
// Protocol-compatible with remote_bridge.py: one JSON line for auth, then
// byte-transparent bidirectional forwarding between a "send" and a "receive"
// endpoint sharing the same room. TLS stays outside this core for now.
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <mstcpip.h>  // tcp_keepalive, SIO_KEEPALIVE_VALS
#include <windows.h>
#define SRB_EXPORT __declspec(dllexport)
using srb_socket_t = SOCKET;
constexpr srb_socket_t SRB_INVALID_SOCKET = INVALID_SOCKET;
#else
#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <netdb.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>
#include <cerrno>
#define SRB_EXPORT __attribute__((visibility("default")))
using srb_socket_t = int;
constexpr srb_socket_t SRB_INVALID_SOCKET = -1;
#endif

namespace srb_bridge {

constexpr std::size_t kLineLimit = 4096;      // matches asyncio limit=4096
constexpr unsigned kHandshakeTimeoutMs = 10000;
constexpr unsigned kDrainTimeoutMs = 30000;
constexpr unsigned kPendingPollMs = 250;
constexpr std::size_t kPumpBlock = 65536;
constexpr std::size_t kMaxPending = 1024;

struct CloseSocket {
    void operator()(srb_socket_t s) const {
        if (s == SRB_INVALID_SOCKET) return;
#if defined(_WIN32)
        closesocket(s);
#else
        ::close(s);
#endif
    }
};

static void close_socket(srb_socket_t s) { CloseSocket{}(s); }

static bool set_recv_timeout(srb_socket_t s, unsigned ms) {
#if defined(_WIN32)
    DWORD value = ms;
    return setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&value), sizeof(value)) == 0;
#else
    timeval value{};
    value.tv_sec = ms / 1000;
    value.tv_usec = static_cast<long>(ms % 1000) * 1000;
    return setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &value, sizeof(value)) == 0;
#endif
}

static bool set_send_timeout(srb_socket_t s, unsigned ms) {
#if defined(_WIN32)
    DWORD value = ms;
    return setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&value), sizeof(value)) == 0;
#else
    timeval value{};
    value.tv_sec = ms / 1000;
    value.tv_usec = static_cast<long>(ms % 1000) * 1000;
    return setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &value, sizeof(value)) == 0;
#endif
}

static void apply_keepalive(srb_socket_t s) {
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_KEEPALIVE, reinterpret_cast<const char*>(&one), sizeof(one));
#if defined(_WIN32)
    tcp_keepalive vals{1, 30000, 10000};
    DWORD returned = 0;
    WSAIoctl(s, SIO_KEEPALIVE_VALS, &vals, sizeof(vals), nullptr, 0, &returned, nullptr, nullptr);
#else
    int idle = 30, interval = 10, count = 3;
#ifdef TCP_KEEPIDLE
    setsockopt(s, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
#endif
#ifdef TCP_KEEPINTVL
    setsockopt(s, IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval));
#endif
#ifdef TCP_KEEPCNT
    setsockopt(s, IPPROTO_TCP, TCP_KEEPCNT, &count, sizeof(count));
#endif
#endif
}

// ---------------------------------------------------------------------------
// Minimal JSON string-field extraction. The Python service uses json.loads;
// here we only need the four string fields of the handshake. Anything that is
// not well-formed makes the handshake fail, same as the Python ValueError path.
// ---------------------------------------------------------------------------
class JsonLine {
  public:
    explicit JsonLine(const std::string& text) : text_(text) {}

    bool field(const char* key, std::string& out) const {
        const std::string quoted = std::string("\"") + key + "\"";
        std::size_t pos = 0;
        while ((pos = text_.find(quoted, pos)) != std::string::npos) {
            std::size_t cursor = pos + quoted.size();
            skip_ws(cursor);
            if (cursor >= text_.size() || text_[cursor] != ':') { pos += quoted.size(); continue; }
            ++cursor;
            skip_ws(cursor);
            if (cursor >= text_.size() || text_[cursor] != '"') return false;
            return parse_string(cursor, out);
        }
        return false;
    }

  private:
    const std::string& text_;

    void skip_ws(std::size_t& cursor) const {
        while (cursor < text_.size() &&
               (text_[cursor] == ' ' || text_[cursor] == '\t' || text_[cursor] == '\r' || text_[cursor] == '\n'))
            ++cursor;
    }

    bool parse_string(std::size_t& cursor, std::string& out) const {
        // text_[cursor] == '"'
        ++cursor;
        out.clear();
        while (cursor < text_.size()) {
            const char ch = text_[cursor++];
            if (ch == '"') return true;
            if (ch == '\\') {
                if (cursor >= text_.size()) return false;
                const char esc = text_[cursor++];
                switch (esc) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        if (cursor + 4 > text_.size()) return false;
                        unsigned code = 0;
                        for (int i = 0; i < 4; ++i) {
                            const char h = text_[cursor++];
                            code <<= 4;
                            if (h >= '0' && h <= '9') code += h - '0';
                            else if (h >= 'a' && h <= 'f') code += h - 'a' + 10;
                            else if (h >= 'A' && h <= 'F') code += h - 'A' + 10;
                            else return false;
                        }
                        if (code < 0x80) {
                            out.push_back(static_cast<char>(code));
                        } else if (code < 0x800) {
                            out.push_back(static_cast<char>(0xC0 | (code >> 6)));
                            out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
                        } else {
                            out.push_back(static_cast<char>(0xE0 | (code >> 12)));
                            out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
                            out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
                        }
                        break;
                    }
                    default: return false;
                }
            } else {
                out.push_back(ch);
            }
        }
        return false;
    }
};

static bool valid_room(const std::string& room) {
    if (room.size() < 16 || room.size() > 128) return false;
    return std::all_of(room.begin(), room.end(), [](unsigned char ch) {
        return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
               (ch >= '0' && ch <= '9') || ch == '_' || ch == '-';
    });
}

struct ConnectionStats {
    std::string id;
    double started = 0.0;
    std::uint64_t sent_bytes = 0;
    std::uint64_t received_bytes = 0;
};

struct PendingEntry {
    srb_socket_t socket = SRB_INVALID_SOCKET;
    bool paired = false;
    bool abandoned = false;
    std::condition_variable ready;
};

using AuthFn = int (*)(void* user, const char* name, const char* password);

class BridgeCore {
  public:
    BridgeCore(AuthFn auth, void* auth_user) : auth_(auth), auth_user_(auth_user) {}

    ~BridgeCore() { stop(); }

    bool listen_on(const char* host, unsigned port) {
        if (listener_ != SRB_INVALID_SOCKET) return false;
#if defined(_WIN32)
        struct WsaInit {
            WsaInit() { WSADATA data; WSAStartup(MAKEWORD(2, 2), &data); }
            ~WsaInit() { WSACleanup(); }
        };
        static WsaInit wsa;
        (void)wsa;
#endif
        std::string node = (host && *host) ? host : "0.0.0.0";
        addrinfo hints{};
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        hints.ai_flags = AI_PASSIVE;
        addrinfo* addresses = nullptr;
        const std::string service = std::to_string(port);
        if (getaddrinfo(node.c_str(), service.c_str(), &hints, &addresses) != 0) return false;
        srb_socket_t listener = SRB_INVALID_SOCKET;
        for (addrinfo* it = addresses; it; it = it->ai_next) {
            listener = socket(it->ai_family, it->ai_socktype, it->ai_protocol);
            if (listener == SRB_INVALID_SOCKET) continue;
            int one = 1;
            setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&one), sizeof(one));
            if (bind(listener, it->ai_addr, static_cast<int>(it->ai_addrlen)) == 0 &&
                ::listen(listener, 128) == 0) {
                bound_port_ = port;
                if (port == 0) {
                    sockaddr_storage actual{};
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
            close_socket(listener);
            listener = SRB_INVALID_SOCKET;
        }
        freeaddrinfo(addresses);
        if (listener == SRB_INVALID_SOCKET) return false;
        listener_ = listener;
        accept_thread_ = std::thread([this] { accept_loop(); });
        return true;
    }

    unsigned bound_port() const { return bound_port_; }

    void stop() {
        stopping_.store(true);
        const srb_socket_t listener = listener_.exchange(SRB_INVALID_SOCKET);
        if (listener != SRB_INVALID_SOCKET) {
            // shutdown() despierta un accept() bloqueado en otro hilo (close() solo no basta en Linux)
#if defined(_WIN32)
            shutdown(listener, SD_BOTH);
#else
            shutdown(listener, SHUT_RDWR);
#endif
            close_socket(listener);
        }
        {
            std::lock_guard<std::mutex> lock(mutex_);
            for (auto& item : pending_) {
                item.second->abandoned = true;
                item.second->ready.notify_all();
            }
        }
        // Close every tracked socket so blocked threads wake up.
        std::vector<srb_socket_t> sockets;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            sockets.assign(open_sockets_.begin(), open_sockets_.end());
        }
        for (srb_socket_t s : sockets) {
#if defined(_WIN32)
            shutdown(s, SD_BOTH);
#else
            shutdown(s, SHUT_RDWR);
#endif
            close_socket(s);
        }
        if (accept_thread_.joinable()) accept_thread_.join();
    }

    std::string snapshot() {
        std::lock_guard<std::mutex> lock(mutex_);
        std::string out = "{\"connections\":[";
        bool first = true;
        for (const auto& item : active_) {
            if (!first) out.push_back(',');
            first = false;
            const ConnectionStats& stats = item.second;
            out += "{\"id\":\"" + stats.id + "\",\"started\":" + std::to_string(stats.started) +
                   ",\"sent_bytes\":" + std::to_string(stats.sent_bytes) +
                   ",\"received_bytes\":" + std::to_string(stats.received_bytes) + "}";
        }
        out += "],\"pending\":" + std::to_string(pending_.size()) +
               ",\"total_bytes\":" + std::to_string(total_bytes_.load()) + "}";
        return out;
    }

  private:
    AuthFn auth_;
    void* auth_user_;
    std::atomic<bool> stopping_{false};
    std::atomic<srb_socket_t> listener_{SRB_INVALID_SOCKET};
    std::atomic<unsigned> bound_port_{0};
    std::thread accept_thread_;
    std::mutex mutex_;
    std::map<std::pair<std::string, std::string>, std::shared_ptr<PendingEntry>> pending_;
    std::map<std::string, ConnectionStats> active_;
    std::vector<srb_socket_t> open_sockets_;
    std::atomic<std::uint64_t> total_bytes_{0};

    static double now_seconds() {
        return std::chrono::duration<double>(
                   std::chrono::system_clock::now().time_since_epoch())
            .count();
    }

    static std::string random_id() {
        static thread_local std::mt19937_64 rng(std::random_device{}());
        static const char* hex = "0123456789abcdef";
        std::string id;
        id.reserve(32);
        for (int i = 0; i < 32; ++i) id.push_back(hex[rng() & 15]);
        return id;
    }

    void track(srb_socket_t s) {
        std::lock_guard<std::mutex> lock(mutex_);
        open_sockets_.push_back(s);
    }

    void untrack(srb_socket_t s) {
        std::lock_guard<std::mutex> lock(mutex_);
        open_sockets_.erase(std::remove(open_sockets_.begin(), open_sockets_.end(), s),
                            open_sockets_.end());
    }

    void accept_loop() {
        const srb_socket_t listener = listener_.load();
        while (!stopping_.load()) {
            sockaddr_storage address{};
            socklen_t length = sizeof(address);
            const srb_socket_t client = accept(listener, reinterpret_cast<sockaddr*>(&address), &length);
            if (client == SRB_INVALID_SOCKET) {
                if (stopping_.load()) break;
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
                continue;
            }
            apply_keepalive(client);
            track(client);
            std::thread([this, client] {
                if (!handle(client)) {
                    untrack(client);
                    close_socket(client);
                }
            }).detach();
        }
    }

    // Read one LF-terminated line, capped at kLineLimit, with the handshake timeout.
    static bool read_line(srb_socket_t s, std::string& line) {
        line.clear();
        while (line.size() < kLineLimit) {
            char ch = 0;
            const int got = recv(s, &ch, 1, 0);
            if (got != 1) return false;
            if (ch == '\n') {
                if (!line.empty() && line.back() == '\r') line.pop_back();
                return true;
            }
            line.push_back(ch);
        }
        return false;
    }

    static bool send_all(srb_socket_t s, const unsigned char* data, std::size_t size) {
        while (size) {
            const int sent = send(s, reinterpret_cast<const char*>(data),
                                  static_cast<int>(std::min<std::size_t>(size, 1 << 20)), 0);
            if (sent <= 0) return false;
            data += sent;
            size -= static_cast<std::size_t>(sent);
        }
        return true;
    }

    // Detect a closed pending connection without consuming bytes.
    static bool peer_gone(srb_socket_t s) {
        char peek = 0;
#if defined(_WIN32)
        u_long mode = 1;
        ioctlsocket(s, FIONBIO, &mode);
        const int got = recv(s, &peek, 1, MSG_PEEK);
        const int error = got == SOCKET_ERROR ? WSAGetLastError() : 0;
        mode = 0;
        ioctlsocket(s, FIONBIO, &mode);
        if (got == 0) return true;
        return got == SOCKET_ERROR && error != WSAEWOULDBLOCK;
#else
        const int got = recv(s, &peek, 1, MSG_PEEK | MSG_DONTWAIT);
        if (got == 0) return true;
        return got < 0 && errno != EWOULDBLOCK && errno != EAGAIN;
#endif
    }

    bool handle(srb_socket_t client) {
        set_recv_timeout(client, kHandshakeTimeoutMs);
        std::string line;
        if (!read_line(client, line)) return false;
        JsonLine json(line);
        std::string user, password, room, role;
        if (!json.field("user", user) || !json.field("password", password) ||
            !json.field("room", room) || !json.field("role", role))
            return false;
        if (!auth_ || !auth_(auth_user_, user.c_str(), password.c_str())) return false;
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
            run_pair(client, opposite_entry, role == "send");
            return true;  // run_pair owns both sockets now
        }

        // No opposite yet: park as pending and wait, mirroring the Python poller.
        auto entry = std::make_shared<PendingEntry>();
        entry->socket = client;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (pending_.count(key) || pending_.size() >= kMaxPending) return false;
            pending_[key] = entry;
        }
        bool paired = false;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            while (!entry->paired && !entry->abandoned && !stopping_.load()) {
                entry->ready.wait_for(lock, std::chrono::milliseconds(kPendingPollMs));
                if (!entry->paired && peer_gone(client)) {
                    entry->abandoned = true;
                    break;
                }
            }
            paired = entry->paired;
            if (!paired) pending_.erase(key);
        }
        return paired;  // paired: run_pair owns this socket; caller must not close it
    }

    void run_pair(srb_socket_t client, const std::shared_ptr<PendingEntry>& opposite_entry,
                  bool client_is_send) {
        const srb_socket_t peer = opposite_entry->socket;
        set_recv_timeout(client, 0);   // back to blocking-with-no-timeout; pumps use send timeout
        set_recv_timeout(peer, 0);
        set_send_timeout(client, kDrainTimeoutMs);
        set_send_timeout(peer, kDrainTimeoutMs);

        auto stats = std::make_shared<ConnectionStats>();
        stats->id = random_id();
        stats->started = now_seconds();

        {
            std::lock_guard<std::mutex> lock(mutex_);
            opposite_entry->paired = true;
            active_[stats->id] = *stats;
        }
        opposite_entry->ready.notify_all();

        static const char ok_line[] = "OK\n";
        if (!send_all(client, reinterpret_cast<const unsigned char*>(ok_line), 3) ||
            !send_all(peer, reinterpret_cast<const unsigned char*>(ok_line), 3)) {
            finish_pair(stats->id);
            untrack(client);
            untrack(peer);
            close_socket(client);
            close_socket(peer);
            return;
        }

        std::atomic<bool> done{false};
        auto forward = [this, stats, &done](srb_socket_t from, srb_socket_t to, bool sent_direction) {
            std::vector<unsigned char> block(kPumpBlock);
            while (!done.load()) {
                const int got = recv(from, reinterpret_cast<char*>(block.data()),
                                     static_cast<int>(block.size()), 0);
                if (got <= 0) break;
                if (!send_all(to, block.data(), static_cast<std::size_t>(got))) break;
                total_bytes_ += static_cast<std::uint64_t>(got);
                std::lock_guard<std::mutex> lock(mutex_);
                auto it = active_.find(stats->id);
                if (it != active_.end()) {
                    if (sent_direction) it->second.sent_bytes += static_cast<std::uint64_t>(got);
                    else it->second.received_bytes += static_cast<std::uint64_t>(got);
                }
            }
            done.store(true);
#if defined(_WIN32)
            shutdown(to, SD_SEND);
            shutdown(from, SD_RECEIVE);
#else
            shutdown(to, SHUT_WR);
            shutdown(from, SHUT_RD);
#endif
        };

        std::thread pump_a(forward, client, peer, client_is_send);
        std::thread pump_b(forward, peer, client, !client_is_send);
        pump_a.join();
        pump_b.join();
        finish_pair(stats->id);
        untrack(client);
        untrack(peer);
        close_socket(client);
        close_socket(peer);
    }

    void finish_pair(const std::string& id) {
        std::lock_guard<std::mutex> lock(mutex_);
        active_.erase(id);
    }
};

} // namespace srb_bridge

extern "C" {

SRB_EXPORT void* srb_bridge_create(srb_bridge::AuthFn auth, void* user) {
    if (!auth) return nullptr;
    return new (std::nothrow) srb_bridge::BridgeCore(auth, user);
}

SRB_EXPORT int srb_bridge_listen(void* bridge, const char* host, unsigned port) {
    auto* core = static_cast<srb_bridge::BridgeCore*>(bridge);
    return core && core->listen_on(host, port) ? 1 : 0;
}

SRB_EXPORT unsigned srb_bridge_port(void* bridge) {
    auto* core = static_cast<srb_bridge::BridgeCore*>(bridge);
    return core ? core->bound_port() : 0;
}

SRB_EXPORT int srb_bridge_snapshot(void* bridge, char* out, std::size_t capacity) {
    auto* core = static_cast<srb_bridge::BridgeCore*>(bridge);
    if (!core) return -1;
    const std::string snapshot = core->snapshot();
    if (out && capacity > snapshot.size()) {
        std::memcpy(out, snapshot.data(), snapshot.size());
        out[snapshot.size()] = 0;
    }
    return static_cast<int>(snapshot.size());
}

SRB_EXPORT void srb_bridge_stop(void* bridge) {
    auto* core = static_cast<srb_bridge::BridgeCore*>(bridge);
    if (core) core->stop();
}

SRB_EXPORT void srb_bridge_destroy(void* bridge) {
    delete static_cast<srb_bridge::BridgeCore*>(bridge);
}

} // extern "C"
