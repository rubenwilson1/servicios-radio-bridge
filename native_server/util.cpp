#include "util.hpp"

#include <algorithm>
#include <cctype>
#include <cstdarg>
#include <cstring>
#include <ctime>
#include <fcntl.h>
#include <mutex>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#include <vector>

#include <arpa/inet.h>
#include <cerrno>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>

#include <openssl/err.h>
#include <openssl/rand.h>

namespace srb {

// ---------------------------------------------------------------------------
// Registro
// ---------------------------------------------------------------------------
namespace {
std::mutex g_log_mutex;
std::string g_log_path;
}

void log_open(const std::string& state_dir) {
    std::lock_guard<std::mutex> lock(g_log_mutex);
    g_log_path = path_join(state_dir, "error.log");
}

void log_line(const char* level, const std::string& message) {
    const std::string stamp = format_time_utc(now_seconds());
    const std::string line = stamp + " " + level + " " + message;
    {
        std::lock_guard<std::mutex> lock(g_log_mutex);
        std::fprintf(stderr, "%s\n", line.c_str());
        if (!g_log_path.empty()) {
            FILE* file = std::fopen(g_log_path.c_str(), "a");
            if (file) {
                std::fprintf(file, "%s\n", line.c_str());
                std::fclose(file);
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Archivos
// ---------------------------------------------------------------------------
std::string path_join(const std::string& base, const std::string& leaf) {
    if (base.empty()) return leaf;
    if (base.back() == '/') return base + leaf;
    return base + "/" + leaf;
}

bool make_dirs(const std::string& path, unsigned mode) {
    if (path.empty()) return false;
    std::string current;
    for (char ch : path) {
        current.push_back(ch);
        if (ch == '/' && current.size() > 1) {
            if (mkdir(current.c_str(), mode) != 0 && errno != EEXIST) return false;
        }
    }
    if (mkdir(path.c_str(), mode) != 0 && errno != EEXIST) return false;
    return true;
}

bool write_file(const std::string& path, const std::string& text, unsigned mode) {
    const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, mode);
    if (fd < 0) return false;
    std::size_t left = text.size();
    const char* data = text.data();
    while (left) {
        const ssize_t wrote = ::write(fd, data, left);
        if (wrote <= 0) { ::close(fd); return false; }
        data += wrote;
        left -= static_cast<std::size_t>(wrote);
    }
    ::fsync(fd);
    ::close(fd);
    return true;
}

bool atomic_write(const std::string& path, const std::string& text, unsigned mode) {
    const std::string temporary = path + ".tmp-" + random_hex(6);
    if (!write_file(temporary, text, mode)) {
        ::unlink(temporary.c_str());
        return false;
    }
    if (::rename(temporary.c_str(), path.c_str()) != 0) {
        ::unlink(temporary.c_str());
        return false;
    }
    return true;
}

std::string read_file(const std::string& path, bool* ok) {
    if (ok) *ok = false;
    const int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) return "";
    std::string out;
    char buffer[8192];
    for (;;) {
        const ssize_t got = ::read(fd, buffer, sizeof(buffer));
        if (got < 0) { ::close(fd); return ""; }
        if (got == 0) break;
        out.append(buffer, static_cast<std::size_t>(got));
    }
    ::close(fd);
    if (ok) *ok = true;
    return out;
}

bool file_exists(const std::string& path) {
    struct stat st {};
    return ::stat(path.c_str(), &st) == 0;
}

std::int64_t file_mtime_ns(const std::string& path) {
    struct stat st {};
    if (::stat(path.c_str(), &st) != 0) return -1;
#if defined(__APPLE__)
    return static_cast<std::int64_t>(st.st_mtimespec.tv_sec) * 1000000000LL + st.st_mtimespec.tv_nsec;
#else
    return static_cast<std::int64_t>(st.st_mtim.tv_sec) * 1000000000LL + st.st_mtim.tv_nsec;
#endif
}

// ---------------------------------------------------------------------------
// Conn plano
// ---------------------------------------------------------------------------
namespace {

class PlainConn : public Conn {
  public:
    explicit PlainConn(int fd) : fd_(fd) {}
    ~PlainConn() override { close(); }

    long recv(void* data, std::size_t size) override {
        if (fd_ < 0) return -1;
        const ssize_t got = ::recv(fd_, data, size, 0);
        if (got == 0) return 0;
        if (got < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) return -2; // tiempo de espera agotado
            return -1;
        }
        return got;
    }

    bool send_all(const void* data, std::size_t size) override {
        const char* cursor = static_cast<const char*>(data);
        while (size && fd_ >= 0) {
            const ssize_t sent = ::send(fd_, cursor, size > (1 << 20) ? (1 << 20) : size, MSG_NOSIGNAL);
            if (sent <= 0) {
                if (errno == EINTR) continue;
                return false;
            }
            cursor += sent;
            size -= static_cast<std::size_t>(sent);
        }
        return size == 0;
    }

    void shutdown() override {
        if (fd_ >= 0) ::shutdown(fd_, SHUT_RDWR);
    }

    void close() override {
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
    }

    bool secure() const override { return false; }

    std::string peer_ip() const override {
        struct sockaddr_storage address {};
        socklen_t length = sizeof(address);
        if (fd_ < 0 || ::getpeername(fd_, reinterpret_cast<sockaddr*>(&address), &length) != 0) return "";
        return ip_to_string(address);
    }

    void set_timeout(double seconds) override { set_recv_timeout_fd(fd_, seconds); }

    bool peer_gone() override {
        if (fd_ < 0) return true;
        char peek = 0;
        const ssize_t got = ::recv(fd_, &peek, 1, MSG_PEEK | MSG_DONTWAIT);
        if (got == 0) return true;
        return got < 0 && errno != EWOULDBLOCK && errno != EAGAIN;
    }

  protected:
    int fd_;
};

class TlsConn : public Conn {
  public:
    TlsConn(int fd, SSL* ssl) : fd_(fd), ssl_(ssl) {}
    ~TlsConn() override { close(); }

    long recv(void* data, std::size_t size) override {
        if (!ssl_) return -1;
        const int got = SSL_read(ssl_, data, static_cast<int>(std::min<std::size_t>(size, 1 << 20)));
        if (got > 0) return got;
        const int error = SSL_get_error(ssl_, got);
        if (error == SSL_ERROR_ZERO_RETURN) return 0;
        if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) return -2;
        return -1;
    }

    bool send_all(const void* data, std::size_t size) override {
        const char* cursor = static_cast<const char*>(data);
        while (size && ssl_) {
            const int sent = SSL_write(ssl_, cursor, static_cast<int>(std::min<std::size_t>(size, 1 << 20)));
            if (sent <= 0) {
                const int error = SSL_get_error(ssl_, sent);
                if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) continue;
                return false;
            }
            cursor += sent;
            size -= static_cast<std::size_t>(sent);
        }
        return size == 0;
    }

    void shutdown() override {
        if (ssl_) {
            SSL_shutdown(ssl_);
            ::shutdown(fd_, SHUT_RDWR);
        }
    }

    void close() override {
        if (ssl_) {
            SSL_free(ssl_); // libera también el fd asociado con SSL_set_fd? no: lo cerramos aparte
            ssl_ = nullptr;
        }
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
    }

    bool secure() const override { return true; }

    std::string peer_ip() const override {
        struct sockaddr_storage address {};
        socklen_t length = sizeof(address);
        if (fd_ < 0 || ::getpeername(fd_, reinterpret_cast<sockaddr*>(&address), &length) != 0) return "";
        return ip_to_string(address);
    }

    void set_timeout(double seconds) override { set_recv_timeout_fd(fd_, seconds); }

    bool peer_gone() override {
        if (!ssl_) return true;
        if (SSL_pending(ssl_) > 0) return false; // hay datos TLS ya descifrados
        char peek = 0;
        const ssize_t got = ::recv(fd_, &peek, 1, MSG_PEEK | MSG_DONTWAIT);
        if (got == 0) return true;
        // con TLS no podemos mirar dentro; datos presentes no implican cierre
        return got < 0 && errno != EWOULDBLOCK && errno != EAGAIN;
    }

  private:
    int fd_;
    SSL* ssl_;
};

} // namespace

std::unique_ptr<Conn> plain_conn(int fd) { return std::make_unique<PlainConn>(fd); }

std::unique_ptr<Conn> tls_conn(int fd, SSL_CTX* context, double handshake_timeout) {
    SSL* ssl = SSL_new(context);
    if (!ssl) { close_fd(fd); return nullptr; }
    return tls_conn_adopt(fd, ssl, handshake_timeout);
}

std::unique_ptr<Conn> tls_conn_adopt(int fd, SSL* ssl, double handshake_timeout) {
    set_recv_timeout_fd(fd, handshake_timeout);
    set_send_timeout_fd(fd, handshake_timeout);
    SSL_set_fd(ssl, fd);
    SSL_set_accept_state(ssl);
    for (;;) {
        const int result = SSL_do_handshake(ssl);
        if (result == 1) break;
        const int error = SSL_get_error(ssl, result);
        if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) continue;
        SSL_free(ssl);
        close_fd(fd);
        return nullptr;
    }
    set_recv_timeout_fd(fd, 10.0);
    set_send_timeout_fd(fd, 30.0);
    return std::make_unique<TlsConn>(fd, ssl);
}

void close_fd(int fd) {
    if (fd >= 0) ::close(fd);
}

void apply_keepalive(int fd) {
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
#ifdef TCP_KEEPIDLE
    int idle = 30;
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
#endif
#ifdef TCP_KEEPINTVL
    int interval = 10;
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval));
#endif
#ifdef TCP_KEEPCNT
    int count = 3;
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &count, sizeof(count));
#endif
}

void set_recv_timeout_fd(int fd, double seconds) {
    if (fd < 0) return;
    struct timeval value {};
    value.tv_sec = static_cast<time_t>(seconds);
    value.tv_usec = static_cast<suseconds_t>((seconds - static_cast<double>(value.tv_sec)) * 1e6);
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &value, sizeof(value));
}

void set_send_timeout_fd(int fd, double seconds) {
    if (fd < 0) return;
    struct timeval value {};
    value.tv_sec = static_cast<time_t>(seconds);
    value.tv_usec = static_cast<suseconds_t>((seconds - static_cast<double>(value.tv_sec)) * 1e6);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &value, sizeof(value));
}

bool read_line(Conn& conn, std::string& line, std::size_t limit) {
    line.clear();
    while (line.size() < limit) {
        char ch = 0;
        const long got = conn.recv(&ch, 1);
        if (got == -2) continue; // recv con temporizador agotado: el llamador decide parar por su cuenta
        if (got != 1) return false;
        if (ch == '\n') {
            if (!line.empty() && line.back() == '\r') line.pop_back();
            return true;
        }
        line.push_back(ch);
    }
    return false;
}

bool read_exact(Conn& conn, std::string& out, std::size_t size) {
    out.clear();
    out.reserve(size);
    while (out.size() < size) {
        char buffer[65536];
        const std::size_t want = std::min<std::size_t>(sizeof(buffer), size - out.size());
        const long got = conn.recv(buffer, want);
        if (got == -2) continue;
        if (got <= 0) return false;
        out.append(buffer, static_cast<std::size_t>(got));
    }
    return true;
}

// ---------------------------------------------------------------------------
// Varios
// ---------------------------------------------------------------------------
std::string trim(const std::string& text) {
    std::size_t start = 0;
    while (start < text.size() && std::isspace(static_cast<unsigned char>(text[start]))) ++start;
    std::size_t end = text.size();
    while (end > start && std::isspace(static_cast<unsigned char>(text[end - 1]))) --end;
    return text.substr(start, end - start);
}

double now_seconds() {
    struct timespec ts {};
    clock_gettime(CLOCK_REALTIME, &ts);
    return static_cast<double>(ts.tv_sec) + static_cast<double>(ts.tv_nsec) / 1e9;
}

double now_monotonic() {
    struct timespec ts {};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<double>(ts.tv_sec) + static_cast<double>(ts.tv_nsec) / 1e9;
}

std::string format_time_utc(double epoch) {
    const std::time_t when = static_cast<std::time_t>(epoch);
    struct tm parts {};
    gmtime_r(&when, &parts);
    char buffer[40];
    std::snprintf(buffer, sizeof(buffer), "%04d-%02d-%02d %02d:%02d:%02d UTC",
                  parts.tm_year + 1900, parts.tm_mon + 1, parts.tm_mday,
                  parts.tm_hour, parts.tm_min, parts.tm_sec);
    return buffer;
}

std::string format_bytes(double count) {
    static const char* units[] = {"B", "KiB", "MiB", "GiB", "TiB"};
    std::size_t unit = 0;
    while (count >= 1024 && unit < 4) { count /= 1024; ++unit; }
    char buffer[48];
    if (unit == 0) std::snprintf(buffer, sizeof(buffer), "%d B", static_cast<int>(count));
    else std::snprintf(buffer, sizeof(buffer), "%.1f %s", count, units[unit]);
    return buffer;
}

std::string html_escape(const std::string& text) {
    std::string out;
    out.reserve(text.size());
    for (char ch : text) {
        switch (ch) {
            case '&': out += "&amp;"; break;
            case '<': out += "&lt;"; break;
            case '>': out += "&gt;"; break;
            case '"': out += "&quot;"; break;
            case '\'': out += "&#x27;"; break;
            default: out.push_back(ch);
        }
    }
    return out;
}

std::string url_decode(const std::string& text, bool& ok) {
    ok = true;
    std::string out;
    for (std::size_t i = 0; i < text.size(); ++i) {
        const char ch = text[i];
        if (ch == '%') {
            if (i + 2 >= text.size()) { ok = false; return ""; }
            auto hex = [&](char h) -> int {
                if (h >= '0' && h <= '9') return h - '0';
                if (h >= 'a' && h <= 'f') return h - 'a' + 10;
                if (h >= 'A' && h <= 'F') return h - 'A' + 10;
                return -1;
            };
            const int hi = hex(text[i + 1]);
            const int lo = hex(text[i + 2]);
            if (hi < 0 || lo < 0) { ok = false; return ""; }
            out.push_back(static_cast<char>((hi << 4) | lo));
            i += 2;
        } else if (ch == '+') {
            out.push_back(' ');
        } else {
            out.push_back(ch);
        }
    }
    return out;
}

std::string to_lower(std::string text) {
    for (char& ch : text) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    return text;
}

std::string random_token(int bytes) {
    std::vector<unsigned char> raw(static_cast<std::size_t>(bytes));
    RAND_bytes(raw.data(), bytes);
    static const char* alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string out;
    for (std::size_t i = 0; i + 2 < raw.size() + 1; i += 3) {
        const unsigned a = raw[i];
        const unsigned b = i + 1 < raw.size() ? raw[i + 1] : 0;
        const unsigned c = i + 2 < raw.size() ? raw[i + 2] : 0;
        out.push_back(alphabet[a >> 2]);
        out.push_back(alphabet[((a & 3) << 4) | (b >> 4)]);
        if (i + 1 < raw.size()) out.push_back(alphabet[((b & 15) << 2) | (c >> 6)]);
        if (i + 2 < raw.size()) out.push_back(alphabet[c & 63]);
    }
    return out;
}

std::string random_hex(int bytes) {
    std::vector<unsigned char> raw(static_cast<std::size_t>(bytes));
    RAND_bytes(raw.data(), bytes);
    static const char* hex = "0123456789abcdef";
    std::string out;
    for (unsigned char ch : raw) {
        out.push_back(hex[ch >> 4]);
        out.push_back(hex[ch & 15]);
    }
    return out;
}

std::string ip_to_string(const struct sockaddr_storage& address) {
    char buffer[INET6_ADDRSTRLEN] = {};
    if (address.ss_family == AF_INET) {
        const auto* v4 = reinterpret_cast<const sockaddr_in*>(&address);
        inet_ntop(AF_INET, &v4->sin_addr, buffer, sizeof(buffer));
    } else if (address.ss_family == AF_INET6) {
        const auto* v6 = reinterpret_cast<const sockaddr_in6*>(&address);
        inet_ntop(AF_INET6, &v6->sin6_addr, buffer, sizeof(buffer));
        // Las IPv4 mapeadas se muestran como IPv4 para las listas de bloqueo.
        const std::string mapped = "::ffff:";
        std::string out(buffer);
        if (out.rfind(mapped, 0) == 0) return out.substr(mapped.size());
        return out;
    }
    return buffer;
}

} // namespace srb
