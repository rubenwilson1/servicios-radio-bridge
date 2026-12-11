#include "distribution.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstring>
#include <stdexcept>

#include <fcntl.h>
#include <signal.h>

#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

namespace srb {

namespace {
constexpr std::size_t kMaxControl = 65536;
constexpr std::size_t kMaxAudio = 262144;
constexpr std::size_t kMaxHeader = 32768;
const std::string kTunnelPreface = "SRB-TLS/1\n";
const std::string kMagic = "SRB-DISTRIBUTION/1\r\n";

bool valid_user_name(const std::string& user) {
    if (user.empty() || user.size() > 128 || user == "." || user == "..") return false;
    return std::all_of(user.begin(), user.end(), [](unsigned char ch) {
        return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') ||
               (ch >= '0' && ch <= '9') || ch == '_' || ch == '.' || ch == '-';
    });
}

bool is_ip_literal(const std::string& host) {
    in_addr v4 {};
    in6_addr v6 {};
    return inet_pton(AF_INET, host.c_str(), &v4) == 1 || inet_pton(AF_INET6, host.c_str(), &v6) == 1;
}

// Envoltura que devuelve primero unos bytes ya leídos (como PrefixedConnection).
class PrefixConn : public Conn {
  public:
    PrefixConn(Conn& inner, std::string prefix) : inner_(inner), prefix_(std::move(prefix)) {}

    long recv(void* data, std::size_t size) override {
        if (!prefix_.empty()) {
            const std::size_t take = std::min(size, prefix_.size());
            std::memcpy(data, prefix_.data(), take);
            prefix_.erase(0, take);
            return static_cast<long>(take);
        }
        return inner_.recv(data, size);
    }
    bool send_all(const void* data, std::size_t size) override { return inner_.send_all(data, size); }
    void shutdown() override { inner_.shutdown(); }
    void close() override {} // el cierre lo hace el dueño de inner_
    bool secure() const override { return inner_.secure(); }
    std::string peer_ip() const override { return inner_.peer_ip(); }
    void set_timeout(double seconds) override { inner_.set_timeout(seconds); }
    bool peer_gone() override { return prefix_.empty() ? inner_.peer_gone() : false; }

  private:
    Conn& inner_;
    std::string prefix_;
};

struct HttpRequest {
    std::string method;
    std::string target;
    std::vector<std::pair<std::string, std::string>> headers;
    std::string header(const std::string& name) const {
        for (const auto& item : headers)
            if (item.first == name) return item.second;
        return "";
    }
    bool has(const std::string& name) const {
        for (const auto& item : headers)
            if (item.first == name) return true;
        return false;
    }
};

// read_request del Python: estricto, solo GET/HEAD, sin cuerpo.
HttpRequest read_request(Conn& conn) {
    std::string data;
    while (data.find("\r\n\r\n") == std::string::npos) {
        char buffer[4096];
        const std::size_t left = kMaxHeader - data.size();
        if (left == 0) throw std::invalid_argument("Petición HTTP demasiado grande");
        const long got = conn.recv(buffer, std::min<std::size_t>(sizeof(buffer), left));
        if (got == -2) throw std::invalid_argument("Tiempo de espera agotado");
        if (got <= 0) throw std::invalid_argument("Petición HTTP incompleta");
        data.append(buffer, static_cast<std::size_t>(got));
    }
    const std::size_t split = data.find("\r\n\r\n");
    if (split + 4 < data.size()) throw std::invalid_argument("Cuerpo no permitido");
    const std::string head = data.substr(0, split);

    std::vector<std::string> lines;
    std::size_t start = 0;
    for (;;) {
        const std::size_t end = head.find("\r\n", start);
        lines.push_back(head.substr(start, end == std::string::npos ? end : end - start));
        if (end == std::string::npos) break;
        start = end + 2;
    }
    if (lines.empty()) throw std::invalid_argument("Petición vacía");

    // Línea de petición: exactamente tres partes separadas por espacios simples.
    std::vector<std::string> parts;
    std::size_t pstart = 0;
    for (;;) {
        const std::size_t space = lines[0].find(' ', pstart);
        parts.push_back(lines[0].substr(pstart, space == std::string::npos ? space : space - pstart));
        if (space == std::string::npos) break;
        pstart = space + 1;
    }
    if (parts.size() != 3) throw std::invalid_argument("Línea de petición no válida");
    HttpRequest request;
    request.method = parts[0];
    request.target = parts[1];
    if ((request.method != "GET" && request.method != "HEAD") ||
        (parts[2] != "HTTP/1.0" && parts[2] != "HTTP/1.1"))
        throw std::invalid_argument("Petición HTTP no admitida");

    for (std::size_t i = 1; i < lines.size(); ++i) {
        const std::size_t colon = lines[i].find(':');
        if (colon == std::string::npos || colon == 0) throw std::invalid_argument("Cabecera no válida");
        std::string name = to_lower(lines[i].substr(0, colon));
        for (char ch : name)
            if (!std::isalnum(static_cast<unsigned char>(ch)) && ch != '-')
                throw std::invalid_argument("Cabecera no válida");
        if (request.has(name)) throw std::invalid_argument("Cabecera duplicada");
        request.headers.emplace_back(name, trim(lines[i].substr(colon + 1)));
    }
    if (request.has("transfer-encoding")) throw std::invalid_argument("Cuerpo no permitido");
    if (request.has("content-length") && request.header("content-length") != "0")
        throw std::invalid_argument("Cuerpo no permitido");
    return request;
}

// route_mount del Python: devuelve (usuario, mount) o lanza.
std::pair<std::string, std::string> route_mount(const std::string& target, const std::string& assigned_user) {
    if (target.empty() || target[0] != '/' || (target.size() > 1 && target[1] == '/'))
        throw std::invalid_argument("Objetivo no válido");
    std::string path = target;
    const std::size_t query = path.find_first_of("?#");
    if (query != std::string::npos) throw std::invalid_argument("Consulta no permitida");
    bool ok = false;
    path = url_decode(path, ok);
    if (!ok) throw std::invalid_argument("Mount no válido");
    for (unsigned char ch : path)
        if (ch < 32 || ch == 127 || ch == '\\') throw std::invalid_argument("Mount no válido");

    std::vector<std::string> parts_split;
    std::size_t start = 1;
    for (;;) {
        const std::size_t slash = path.find('/', start);
        parts_split.push_back(path.substr(start, slash == std::string::npos ? slash : slash - start));
        if (slash == std::string::npos) break;
        start = slash + 1;
    }
    for (const std::string& part : parts_split)
        if (part.empty() || part == "." || part == "..") throw std::invalid_argument("Mount no válido");
    std::string user = assigned_user;
    std::size_t first = 0;
    if (user.empty()) {
        user = parts_split.front();
        first = 1;
    }
    if (!valid_user_name(user) || first >= parts_split.size())
        throw std::invalid_argument("Usuario o mount no válido");
    std::string mount;
    for (std::size_t i = first; i < parts_split.size(); ++i) mount += "/" + parts_split[i];
    return {user, mount};
}

const std::map<int, std::string> kReasons = {
    {200, "OK"}, {307, "Temporary Redirect"}, {400, "Bad Request"}, {401, "Unauthorized"},
    {403, "Forbidden"}, {404, "Not Found"}, {409, "Conflict"}, {503, "Service Unavailable"},
};

bool respond(Conn& conn, int status, const std::vector<std::pair<std::string, std::string>>& headers = {}) {
    std::string reason = "Error";
    const auto found = kReasons.find(status);
    if (found != kReasons.end()) reason = found->second;
    std::string out = "HTTP/1.0 " + std::to_string(status) + " " + reason + "\r\nConnection: close\r\n";
    for (const auto& item : headers) {
        std::string value = item.second;
        value.erase(std::remove(value.begin(), value.end(), '\r'), value.end());
        value.erase(std::remove(value.begin(), value.end(), '\n'), value.end());
        out += item.first + ": " + value + "\r\n";
    }
    out += "\r\n";
    return conn.send_all(out.data(), out.size());
}

} // namespace

// ---------------------------------------------------------------------------
// TunnelFrames
// ---------------------------------------------------------------------------
void TunnelFrames::send(unsigned char kind, const std::string& payload, const std::string& name) {
    const std::size_t limit = kind == CONTROL ? kMaxControl : kMaxAudio;
    const std::size_t size = payload.size() + (name.empty() ? 0 : 2 + name.size());
    if (payload.empty() || size > limit) throw std::invalid_argument("Tamaño de trama no válido");
    std::string frame;
    frame.reserve(5 + size);
    frame.push_back(static_cast<char>(kind));
    const std::uint32_t wire = htonl(static_cast<std::uint32_t>(size));
    frame.append(reinterpret_cast<const char*>(&wire), 4);
    if (!name.empty()) {
        const std::uint16_t name_size = htons(static_cast<std::uint16_t>(name.size()));
        frame.append(reinterpret_cast<const char*>(&name_size), 2);
        frame.append(name);
    }
    frame.append(payload);
    // El temporizador de envío del socket (30 s) cubre los atascos, como el
    // timer de 10 s + drain del Python.
    if (!conn_.send_all(frame.data(), frame.size())) throw std::runtime_error("Túnel de distribución cerrado");
}

void TunnelFrames::send_control(const Json& message) {
    if (!message.is_object()) throw std::invalid_argument("Se esperaba un objeto de control");
    std::lock_guard<std::mutex> lock(write_mutex_);
    send(CONTROL, message.dump(), "");
}

void TunnelFrames::send_audio(const std::string& mount, const std::string& data) {
    if (mount.empty() || mount.size() > 1024 || data.empty())
        throw std::invalid_argument("Trama de audio no válida");
    std::lock_guard<std::mutex> lock(write_mutex_);
    send(AUDIO, data, mount);
}

bool TunnelFrames::receive(unsigned char& kind, Json& message, std::string& mount, std::string& data) {
    std::string header;
    if (!read_exact(conn_, header, 5)) return false;
    kind = static_cast<unsigned char>(header[0]);
    std::uint32_t wire = 0;
    std::memcpy(&wire, header.data() + 1, 4);
    const std::uint32_t size = ntohl(wire);
    if (kind != CONTROL && kind != AUDIO) throw std::invalid_argument("Trama desconocida");
    const std::size_t limit = kind == CONTROL ? kMaxControl : kMaxAudio;
    if (size == 0 || size > limit) throw std::invalid_argument("Tamaño de trama no válido");
    std::string payload;
    if (!read_exact(conn_, payload, size)) return false;
    if (kind == CONTROL) {
        message = Json::parse(payload);
        if (!message.is_object()) throw std::invalid_argument("Objeto de control no válido");
        return true;
    }
    if (payload.size() < 3) throw std::invalid_argument("Trama de audio no válida");
    std::uint16_t name_size = 0;
    std::memcpy(&name_size, payload.data(), 2);
    name_size = ntohs(name_size);
    if (name_size == 0 || name_size > 1024 || payload.size() <= static_cast<std::size_t>(name_size) + 2)
        throw std::invalid_argument("Longitud de mount no válida");
    mount = payload.substr(2, name_size);
    data = payload.substr(2 + name_size);
    return true;
}

// ---------------------------------------------------------------------------
// Listener (oyente de audiencia)
// ---------------------------------------------------------------------------
Listener::Listener(std::string mount_name) : mount(std::move(mount_name)), id(random_hex(16)) {}

void Listener::push(const std::string& chunk) {
    if (closed_.load()) return;
    std::lock_guard<std::mutex> lock(mutex_);
    if (queue_.size() >= kMaxQueue) {
        closed_ = true;
        ready_.notify_all();
        return;
    }
    queue_.push_back(chunk);
    ready_.notify_one();
}

bool Listener::take(std::string& chunk, double timeout_s) {
    std::unique_lock<std::mutex> lock(mutex_);
    ready_.wait_for(lock, std::chrono::duration<double>(timeout_s),
                    [&] { return !queue_.empty() || closed_.load(); });
    if (queue_.empty()) return false;
    chunk = std::move(queue_.front());
    queue_.pop_front();
    return true;
}

void Listener::close() {
    closed_ = true;
    ready_.notify_all();
}

// ---------------------------------------------------------------------------
// OriginSession
// ---------------------------------------------------------------------------
OriginSession::OriginSession(std::string name, TunnelFrames* frames)
    : username(std::move(name)), frames_(frames), started_(now_monotonic()) {}

Json OriginSession::authorize(const std::string& mount, const Json& headers, bool secure, bool head,
                              std::shared_ptr<Listener>* out, double timeout_s) {
    auto listener = std::make_shared<Listener>(mount);
    auto reply = std::make_shared<PendingReply>();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (closed_.load()) throw std::runtime_error("Origen desconectado");
        pending_[listener->id] = reply;
    }
    Json result;
    bool admitted = false;
    try {
        Json control = Json::make_object();
        control.set("op", Json::make_str("authorize"));
        control.set("id", Json::make_str(listener->id));
        control.set("mount", Json::make_str(mount));
        control.set("headers", headers);
        control.set("secure", Json::make_bool(secure));
        control.set("head", Json::make_bool(head));
        frames_->send_control(control);
        {
            std::unique_lock<std::mutex> lock(reply->mutex);
            reply->ready.wait_for(lock, std::chrono::duration<double>(timeout_s),
                                  [&] { return reply->arrived; });
            if (!reply->arrived) {
                result = Json::make_object();
                result.set("status", Json::make_int(503));
            } else {
                result = reply->message;
            }
        }
        if (result.get_int("status") == 200 && !head) {
            std::lock_guard<std::mutex> lock(mutex_);
            if (closed_.load()) throw std::runtime_error("Origen desconectado");
            audience_[listener->id] = listener;
            admitted = true;
            if (!titles_.count(mount)) titles_[mount] = result.get_str("title");
            if (out) *out = listener;
        }
    } catch (...) {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            pending_.erase(listener->id);
        }
        if (!admitted) {
            try {
                Json release_msg = Json::make_object();
                release_msg.set("op", Json::make_str("release"));
                release_msg.set("id", Json::make_str(listener->id));
                frames_->send_control(release_msg);
            } catch (...) {}
        }
        throw;
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        pending_.erase(listener->id);
    }
    if (!admitted) {
        try {
            Json release_msg = Json::make_object();
            release_msg.set("op", Json::make_str("release"));
            release_msg.set("id", Json::make_str(listener->id));
            frames_->send_control(release_msg);
        } catch (...) {}
    }
    return result;
}

void OriginSession::release(const std::shared_ptr<Listener>& listener) {
    listener->close();
    bool removed = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        removed = audience_.erase(listener->id) > 0;
    }
    if (removed && !closed_.load()) {
        try {
            Json message = Json::make_object();
            message.set("op", Json::make_str("release"));
            message.set("id", Json::make_str(listener->id));
            frames_->send_control(message);
        } catch (...) {}
    }
}

void OriginSession::broadcast(const std::string& mount, const std::string& chunk) {
    std::vector<std::shared_ptr<Listener>> targets;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        traffic_[mount].first += chunk.size();
        record_rate(mount, 0, chunk.size());
        for (const auto& item : audience_)
            if (item.second->mount == mount) targets.push_back(item.second);
    }
    for (const auto& listener : targets) listener->push(chunk);
}

void OriginSession::authorization_result(const Json& message) {
    std::shared_ptr<PendingReply> reply;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto found = pending_.find(message.get_str("id"));
        if (found != pending_.end()) reply = found->second;
    }
    if (reply) {
        std::lock_guard<std::mutex> lock(reply->mutex);
        reply->message = message;
        reply->arrived = true;
        reply->ready.notify_all();
    }
}

void OriginSession::metadata(const std::string& mount, const std::string& title_text) {
    std::lock_guard<std::mutex> lock(mutex_);
    titles_[mount] = title_text.substr(0, 4096);
}

std::string OriginSession::title(const std::string& mount) {
    std::lock_guard<std::mutex> lock(mutex_);
    const auto found = titles_.find(mount);
    return found == titles_.end() ? "" : found->second;
}

void OriginSession::record_sent(const std::string& mount, std::uint64_t size) {
    std::lock_guard<std::mutex> lock(mutex_);
    traffic_[mount].second += size;
    record_rate(mount, 1, size);
}

void OriginSession::record_rate(const std::string& mount, int direction, std::uint64_t size) {
    // llamado con mutex_ tomado
    const auto second = static_cast<std::int64_t>(now_monotonic());
    auto& buckets = rate_buckets_[mount];
    if (buckets.empty() || static_cast<std::int64_t>(buckets.back()[0]) != second) {
        buckets.push_back({static_cast<double>(second), 0.0, 0.0});
        if (buckets.size() > 6) buckets.pop_front();
    }
    buckets.back()[direction + 1] += static_cast<double>(size);
}

std::pair<double, double> OriginSession::rates(const std::string& mount) {
    // llamado con mutex_ tomado
    const auto second = static_cast<std::int64_t>(now_monotonic());
    double in = 0, out = 0;
    for (const auto& bucket : rate_buckets_[mount]) {
        const auto at = static_cast<std::int64_t>(bucket[0]);
        if (second - 5 <= at && at < second) {
            in += bucket[1];
            out += bucket[2];
        }
    }
    auto round2 = [](double v) { return std::floor(v * 100 + 0.5) / 100; };
    return {round2(in * 8 / 5 / 1000), round2(out * 8 / 5 / 1000)};
}

Json OriginSession::statistics() {
    std::lock_guard<std::mutex> lock(mutex_);
    std::map<std::string, std::uint64_t> mounts;
    for (const auto& item : traffic_) mounts[item.first] = 0;
    std::uint64_t total_listeners = 0;
    for (const auto& item : audience_) {
        if (!item.second->closed()) {
            mounts[item.second->mount] += 1;
            total_listeners += 1;
        }
    }
    Json mount_list = Json::make_array();
    for (const auto& item : mounts) {
        const auto rate = rates(item.first);
        const auto traffic = traffic_[item.first];
        Json entry = Json::make_object();
        entry.set("mount", Json::make_str(item.first));
        entry.set("listeners", Json::make_int(static_cast<std::int64_t>(item.second)));
        entry.set("title", Json::make_str(titles_.count(item.first) ? titles_[item.first] : ""));
        entry.set("received_bytes", Json::make_int(static_cast<std::int64_t>(traffic.first)));
        entry.set("received_kbps", Json::make_num(rate.first));
        entry.set("sent_kbps", Json::make_num(rate.second));
        entry.set("sent_bytes", Json::make_int(static_cast<std::int64_t>(traffic.second)));
        mount_list.push(entry);
    }
    Json out = Json::make_object();
    out.set("username", Json::make_str(username));
    out.set("listeners", Json::make_int(static_cast<std::int64_t>(total_listeners)));
    out.set("uptime_seconds", Json::make_num(now_monotonic() - started_));
    out.set("mounts", mount_list);
    return out;
}

void OriginSession::close() {
    std::vector<std::shared_ptr<Listener>> listeners;
    std::vector<std::shared_ptr<PendingReply>> replies;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        closed_ = true;
        for (auto& item : audience_) listeners.push_back(item.second);
        audience_.clear();
        for (auto& item : pending_) replies.push_back(item.second);
        pending_.clear();
    }
    for (auto& listener : listeners) listener->close();
    for (auto& reply : replies) {
        std::lock_guard<std::mutex> lock(reply->mutex);
        reply->message = Json::make_object();
        reply->message.set("status", Json::make_int(503));
        reply->arrived = true;
        reply->ready.notify_all();
    }
}

// ---------------------------------------------------------------------------
// OriginRegistry
// ---------------------------------------------------------------------------
void OriginRegistry::register_session(const std::shared_ptr<OriginSession>& session) {
    std::lock_guard<std::mutex> lock(mutex_);
    if (sessions_.count(session->username)) throw std::invalid_argument("Origen ya conectado");
    sessions_[session->username] = session;
}

std::shared_ptr<OriginSession> OriginRegistry::get(const std::string& username) {
    std::lock_guard<std::mutex> lock(mutex_);
    const auto found = sessions_.find(username);
    return found == sessions_.end() ? nullptr : found->second;
}

void OriginRegistry::remove(const std::shared_ptr<OriginSession>& session) {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        const auto found = sessions_.find(session->username);
        if (found != sessions_.end() && found->second == session) sessions_.erase(found);
    }
    session->close();
}

Json OriginRegistry::statistics() {
    std::vector<std::shared_ptr<OriginSession>> sessions;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        for (const auto& item : sessions_) sessions.push_back(item.second);
    }
    Json origins = Json::make_array();
    std::int64_t listeners = 0;
    for (const auto& session : sessions) {
        if (session->closed()) continue;
        Json stats = session->statistics();
        listeners += stats.get_int("listeners");
        origins.push(stats);
    }
    Json out = Json::make_object();
    out.set("origins", origins);
    out.set("listeners", Json::make_int(listeners));
    return out;
}

} // namespace srb

namespace srb {

// ---------------------------------------------------------------------------
// DistributionService
// ---------------------------------------------------------------------------
DistributionService::DistributionService(std::string state_dir, Credentials* credentials, Json config)
    : state_dir_(std::move(state_dir)), credentials_(credentials), config_(std::move(config)) {
    host_ = config_.get_str("host", "0.0.0.0");
    port_ = static_cast<unsigned>(config_.get_int("port", 8000));

    // Dominios iniciales.
    for (const auto& item : config_.get("domains").object) {
        if (!item.second.is_str() || item.second.str.empty()) continue;
        domains_[normalize_host(item.first)] = item.second.str;
    }

    // Certificados iniciales: entradas propias + ACME activas (las ACME sustituyen).
    reload_certificates();
    tunnel_context_ = internal_tunnel_context(state_dir_);
    if (!tunnel_context_) throw std::runtime_error("No se pudo crear el certificado interno del túnel");
}

DistributionService::~DistributionService() { stop(); }

Json DistributionService::current_distribution() const {
    const Json config = Json::parse_file(path_join(state_dir_, "config.json"), Json::make_object());
    const Json& dist = config.get("distribution");
    return dist.is_object() ? dist : Json::make_object();
}

std::pair<std::vector<CertEntry>, std::string> DistributionService::certificate_config() const {
    const Json dist = current_distribution();
    const Json acme = dist.get("acme");
    const std::string root = acme.get_str("root").empty()
                                 ? path_join(state_dir_, "acme")
                                 : acme.get_str("root");
    std::vector<std::string> automatic;
    for (const Json& entry : acme.get("entries").array)
        if (entry.get_bool("enabled")) automatic.push_back(normalize_host(entry.get_str("host")));

    std::vector<CertEntry> entries;
    for (const Json& entry : dist.get("certificates").array) {
        std::string host;
        try {
            host = normalize_host(entry.get_str("host"));
        } catch (const std::invalid_argument&) {
            continue;
        }
        if (std::find(automatic.begin(), automatic.end(), host) != automatic.end()) continue;
        entries.push_back({host, entry.get_str("certificate"), entry.get_str("key")});
    }
    for (const std::string& host : automatic) {
        const std::string folder = path_join(root, [&] {
            std::string safe = host;
            std::replace(safe.begin(), safe.end(), ':', '_');
            return safe;
        }());
        entries.push_back({host, path_join(path_join(folder, "certificates"), host + ".crt"),
                           path_join(path_join(folder, "certificates"), host + ".key")});
    }
    return {entries, dist.get_str("default_host")};
}

void DistributionService::reload_certificates() {
    const auto config = certificate_config();
    std::vector<CertEntry> available;
    for (const CertEntry& entry : config.first)
        if (file_exists(entry.certificate) && file_exists(entry.key)) available.push_back(entry);
    certificates_.replace(available, config.second);
    log_line("INFO", "Certificados de distribución cargados: " + std::to_string(available.size()));
}

void DistributionService::start() {
    // Oyente TCP dual (TLS o plano según el primer byte).
    addrinfo hints {};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    addrinfo* addresses = nullptr;
    if (getaddrinfo(host_.c_str(), std::to_string(port_).c_str(), &hints, &addresses) != 0)
        throw std::runtime_error("No se pudo resolver " + host_);
    int listener = -1;
    for (addrinfo* it = addresses; it; it = it->ai_next) {
        listener = socket(it->ai_family, it->ai_socktype, it->ai_protocol);
        if (listener < 0) continue;
        int one = 1;
        setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        if (bind(listener, it->ai_addr, static_cast<socklen_t>(it->ai_addrlen)) == 0 &&
            ::listen(listener, 128) == 0)
            break;
        close_fd(listener);
        listener = -1;
    }
    freeaddrinfo(addresses);
    if (listener < 0)
        throw std::runtime_error("La distribución no pudo escuchar en " + host_ + ":" + std::to_string(port_));
    listener_ = listener;
    stopping_ = false;
    accept_thread_ = std::thread([this] { accept_loop(); });
    watch_thread_ = std::thread([this] { watch_loop(); });
    certwatch_thread_ = std::thread([this] { certwatch_loop(); });
    acme_thread_ = std::thread([this] { acme_loop(); });
    log_line("INFO", "Distribución HTTP escuchando en " + host_ + ":" + std::to_string(port_));
}

void DistributionService::stop() {
    stopping_ = true;
    const int listener = listener_;
    listener_ = -1;
    if (listener >= 0) {
        ::shutdown(listener, SHUT_RDWR);
        close_fd(listener);
    }
    std::vector<Conn*> clients;
    {
        std::lock_guard<std::mutex> lock(clients_mutex_);
        clients.assign(clients_.begin(), clients_.end());
    }
    for (Conn* conn : clients) conn->shutdown();
    if (accept_thread_.joinable()) accept_thread_.join();
    if (watch_thread_.joinable()) watch_thread_.join();
    if (certwatch_thread_.joinable()) certwatch_thread_.join();
    if (acme_thread_.joinable()) acme_thread_.join();
    if (tunnel_context_) {
        SSL_CTX_free(tunnel_context_);
        tunnel_context_ = nullptr;
    }
    ::unlink(path_join(state_dir_, "distribution-statistics.json").c_str());
}

void DistributionService::accept_loop() {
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
        if (ip_block::is_blocked(state_dir_, ip_to_string(address))) {
            close_fd(client);
            continue;
        }
        apply_keepalive(client);
        std::thread([this, client] { serve(client); }).detach();
    }
}

void DistributionService::serve(int fd) {
    std::unique_ptr<Conn> conn;
    bool secure = false;
    bool internal = false;
    try {
        set_recv_timeout_fd(fd, 10.0);
        set_send_timeout_fd(fd, 30.0);
        char first = 0;
        const ssize_t peeked = ::recv(fd, &first, 1, MSG_PEEK);
        if (peeked != 1) { close_fd(fd); return; }
        secure = first == '\x16';
        if (!secure && tunnel_context_ && first == 'S') {
            // Túnel interno: prefacio en claro y luego TLS con el certificado interno.
            std::string preface;
            while (preface.size() < kTunnelPreface.size()) {
                char buffer[16];
                const ssize_t part = ::recv(fd, buffer, kTunnelPreface.size() - preface.size(), 0);
                if (part <= 0) { close_fd(fd); return; }
                preface.append(buffer, static_cast<std::size_t>(part));
            }
            if (preface != kTunnelPreface) { close_fd(fd); return; }
            conn = tls_conn(fd, tunnel_context_, 10.0);
            internal = secure = true;
        } else if (secure) {
            SSL* ssl = certificates_.new_connection();
            if (!ssl) {
                log_line("WARNING", "Conexión TLS de distribución sin certificado configurado");
                close_fd(fd);
                return;
            }
            conn = tls_conn_adopt(fd, ssl, 10.0);
        } else {
            conn = plain_conn(fd);
        }
        if (!conn) return; // tls_conn cierra el fd al fallar
        {
            std::lock_guard<std::mutex> lock(clients_mutex_);
            clients_.push_back(conn.get());
        }
        handle(*conn, secure, internal);
    } catch (const std::exception& error) {
        log_line("WARNING", std::string("Conexión de distribución cerrada: ") + error.what());
    } catch (...) {
        log_line("WARNING", "Conexión de distribución cerrada");
    }
    if (conn) {
        std::lock_guard<std::mutex> lock(clients_mutex_);
        clients_.erase(std::remove(clients_.begin(), clients_.end(), conn.get()), clients_.end());
        conn->close();
    }
}

void DistributionService::handle(Conn& conn, bool secure, bool internal) {
    if (internal) {
        receive_origin(conn, secure);
        return;
    }
    char first = 0;
    const long got = conn.recv(&first, 1);
    if (got != 1) return;
    PrefixConn prefixed(conn, std::string(1, first));
    if (first == 'S') receive_origin(prefixed, secure);
    else serve_audience(prefixed, secure);
}

void DistributionService::receive_origin(Conn& conn, bool secure) {
    if (!secure) throw std::invalid_argument("El túnel de origen requiere TLS");
    std::string magic;
    if (!read_exact(conn, magic, kMagic.size()) || magic != kMagic)
        throw std::invalid_argument("Protocolo de distribución no válido");

    TunnelFrames frames(conn);
    unsigned char kind = 0;
    Json message;
    std::string mount, chunk;
    if (!frames.receive(kind, message, mount, chunk) || kind != TunnelFrames::CONTROL ||
        message.get_str("op") != "login")
        throw std::invalid_argument("Se esperaba el login del origen");

    const std::string username = message.get_str("username");
    const std::string password = message.get_str("password");
    const Json initial = credentials_->read().get(username);
    auto signature = [](const Json& entry) {
        return entry.get_str("salt") + "|" + entry.get_str("password_digest") + "|" +
               (entry.get_bool("enabled") ? "1" : "0") + "|" +
               (entry.get_bool("distribution") ? "1" : "0");
    };
    if (!valid_user_name(username) || !credentials_->authorize_distribution(username, password)) {
        ip_block::record_failure(state_dir_, conn.peer_ip());
        Json reply = Json::make_object();
        reply.set("op", Json::make_str("login_result"));
        reply.set("status", Json::make_int(403));
        frames.send_control(reply);
        return;
    }
    const std::string authenticated = signature(initial);
    if (signature(credentials_->read().get(username)) != authenticated) {
        Json reply = Json::make_object();
        reply.set("op", Json::make_str("login_result"));
        reply.set("status", Json::make_int(403));
        frames.send_control(reply);
        return;
    }

    auto session = std::make_shared<OriginSession>(username, &frames);
    try {
        registry_.register_session(session);
    } catch (const std::invalid_argument&) {
        Json reply = Json::make_object();
        reply.set("op", Json::make_str("login_result"));
        reply.set("status", Json::make_int(409));
        frames.send_control(reply);
        return;
    }

    std::atomic<bool> stop_check{false};
    std::atomic<double> last_pong{now_monotonic()};
    std::thread watcher([&] {
        while (!stop_check.load()) {
            for (int i = 0; i < 8 && !stop_check.load(); ++i)
                std::this_thread::sleep_for(std::chrono::milliseconds(250));
            if (stop_check.load()) break;
            bool allowed = false;
            try {
                const Json current = credentials_->read().get(username);
                allowed = signature(current) == authenticated &&
                          current.get_bool("enabled") && current.get_bool("distribution");
            } catch (...) {
                allowed = false;
            }
            if (allowed) {
                if (now_monotonic() - last_pong.load() > 30) {
                    allowed = false;
                } else {
                    try {
                        Json ping = Json::make_object();
                        ping.set("op", Json::make_str("ping"));
                        frames.send_control(ping);
                    } catch (...) {
                        allowed = false;
                    }
                }
            }
            if (!allowed) {
                session->close();
                conn.shutdown();
                return;
            }
        }
    });

    try {
        Json reply = Json::make_object();
        reply.set("op", Json::make_str("login_result"));
        reply.set("status", Json::make_int(200));
        frames.send_control(reply);
        conn.set_timeout(0);
        while (!session->closed()) {
            if (!frames.receive(kind, message, mount, chunk)) break;
            if (kind == TunnelFrames::AUDIO) {
                session->broadcast(mount, chunk);
            } else if (message.get_str("op") == "authorization_result") {
                session->authorization_result(message);
            } else if (message.get_str("op") == "metadata") {
                if (message.get("mount").is_str() && message.get("title").is_str())
                    session->metadata(message.get_str("mount"), message.get_str("title"));
            } else if (message.get_str("op") == "pong") {
                last_pong = now_monotonic();
            } else {
                throw std::invalid_argument("Mensaje de control del origen desconocido");
            }
        }
    } catch (...) {
        // el túnel se cierra igualmente en la salida
    }
    stop_check = true;
    registry_.remove(session);
    if (watcher.joinable()) watcher.join();
}

void DistributionService::serve_audience(Conn& conn, bool secure) {
    HttpRequest request;
    std::string host;
    std::string assigned_user;
    std::string username;
    std::string mount;
    try {
        request = read_request(conn);
        const std::string authority = request.header("host");
        if (!authority.empty()) {
            for (char ch : authority)
                if (std::isspace(static_cast<unsigned char>(ch)) || ch == '/' || ch == '\\' ||
                    ch == '@' || ch == '?' || ch == '#')
                    throw std::invalid_argument("Host no válido");
            std::string name = authority;
            if (!name.empty() && name.front() == '[') {
                const std::size_t close = name.find(']');
                if (close == std::string::npos) throw std::invalid_argument("Host no válido");
                name = name.substr(1, close - 1);
            } else {
                const std::size_t colon = name.rfind(':');
                if (colon != std::string::npos && name.find(':') == colon) {
                    bool numeric = colon + 1 < name.size();
                    for (std::size_t i = colon + 1; i < name.size(); ++i)
                        if (!std::isdigit(static_cast<unsigned char>(name[i]))) numeric = false;
                    if (numeric) name = name.substr(0, colon);
                }
            }
            host = normalize_host(name);
            std::lock_guard<std::mutex> lock(domains_mutex_);
            const auto found = domains_.find(host);
            if (found != domains_.end()) assigned_user = found->second;
        }
        const auto routed = route_mount(request.target, assigned_user);
        username = routed.first;
        mount = routed.second;
    } catch (const std::exception&) {
        respond(conn, 400);
        return;
    }

    if (!secure && !host.empty() && certificates_.valid_for(host)) {
        std::string destination = host;
        if (host.find(':') != std::string::npos) destination = "[" + host + "]";
        respond(conn, 307, {{"Location", "https://" + destination + ":" + std::to_string(port_) +
                                          request.target}});
        return;
    }
    if (!secure && request.has("authorization")) {
        respond(conn, 403);
        return;
    }

    auto session = registry_.get(username);
    if (!session) {
        respond(conn, 503);
        return;
    }

    std::shared_ptr<Listener> listener;
    Json result;
    try {
        Json headers = Json::make_object();
        for (const char* name : {"authorization", "icy-metadata"})
            if (request.has(name)) headers.set(name, Json::make_str(request.header(name)));
        result = session->authorize(mount, headers, secure, request.method == "HEAD", &listener);
    } catch (const std::exception&) {
        respond(conn, 503);
        return;
    }
    const int status = static_cast<int>(result.get_int("status", 503));
    if (status != 200) {
        std::vector<std::pair<std::string, std::string>> extra;
        if (status == 401 && secure) extra.emplace_back("WWW-Authenticate", "Basic realm=\"Radio\"");
        respond(conn, status, extra);
        return;
    }

    const int metaint = request.header("icy-metadata") == "1" ? 8192 : 0;
    std::vector<std::pair<std::string, std::string>> headers = {
        {"Content-Type", result.get_str("content_type", "audio/mpeg")},
        {"icy-name", result.get_str("name")},
        {"icy-genre", result.get_str("genre")},
        {"icy-br", result.get_str("bitrate")},
        {"Cache-Control", "no-cache, no-store"},
        {"Access-Control-Allow-Origin", "*"},
    };
    if (metaint) headers.emplace_back("icy-metaint", std::to_string(metaint));
    respond(conn, 200, headers);
    if (request.method == "HEAD") return;

    // Bucle de streaming con inyección ICY (como serve_audience del Python).
    conn.set_timeout(0);
    std::size_t remaining = static_cast<std::size_t>(metaint);
    std::string last_title;
    bool has_title = false;
    auto send_payload = [&](const void* data, std::size_t size) {
        if (!conn.send_all(data, size)) return false;
        session->record_sent(mount, size);
        return true;
    };
    while (!listener->closed()) {
        std::string chunk;
        if (!listener->take(chunk, 1.0)) {
            if (listener->closed()) break;
            if (conn.peer_gone()) break;
            continue;
        }
        const char* cursor = chunk.data();
        std::size_t left = chunk.size();
        bool failed = false;
        while (left && !failed) {
            if (!metaint) {
                failed = !send_payload(cursor, left);
                break;
            }
            const std::size_t part = std::min(left, remaining);
            if (!send_payload(cursor, part)) { failed = true; break; }
            cursor += part;
            left -= part;
            remaining -= part;
            if (remaining == 0) {
                const std::string title = session->title(mount);
                if (has_title && title == last_title) {
                    const unsigned char zero = 0;
                    if (!send_payload(&zero, 1)) { failed = true; break; }
                } else {
                    std::string label = "StreamTitle='";
                    for (std::size_t i = 0; i < title.size() && label.size() < 4080; ++i) {
                        const unsigned char ch = static_cast<unsigned char>(title[i]);
                        if (ch == '\'') label += "\xe2\x80\x99";
                        else if (ch) label += static_cast<char>(ch);
                    }
                    label += "';";
                    const std::size_t count = std::min<std::size_t>(label.size(), 4080);
                    const std::size_t blocks = (count + 15) / 16;
                    std::string framed;
                    framed.push_back(static_cast<char>(blocks));
                    framed.append(label.data(), count);
                    framed.append(blocks * 16 - count, '\0');
                    if (!send_payload(framed.data(), framed.size())) { failed = true; break; }
                    last_title = title;
                    has_title = true;
                }
                remaining = static_cast<std::size_t>(metaint);
            }
        }
        if (failed) break;
    }
    session->release(listener);
}

void DistributionService::watch_loop() {
    std::int64_t previous_stamp = -1;
    while (!stopping_.load()) {
        try {
            const std::string config_path = path_join(state_dir_, "config.json");
            const std::int64_t stamp = file_mtime_ns(config_path);
            if (stamp != previous_stamp) {
                const Json dist = current_distribution();
                std::map<std::string, std::string> updated;
                for (const auto& item : dist.get("domains").object) {
                    if (!item.second.is_str() || item.second.str.empty()) continue;
                    updated[normalize_host(item.first)] = item.second.str;
                }
                {
                    std::lock_guard<std::mutex> lock(domains_mutex_);
                    domains_ = std::move(updated);
                }
                previous_stamp = stamp;
            }
        } catch (const std::exception& error) {
            log_line("WARNING", std::string("No se pudieron recargar los dominios: ") + error.what());
        }
        try {
            Json snapshot = registry_.statistics();
            snapshot.set("updated", Json::make_num(now_seconds()));
            atomic_write(path_join(state_dir_, "distribution-statistics.json"), snapshot.dump());
        } catch (...) {
            log_line("WARNING", "No se pudieron publicar las estadísticas de distribución");
        }
        for (int i = 0; i < 8 && !stopping_.load(); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
    }
}

void DistributionService::certwatch_loop() {
    std::string previous;
    while (!stopping_.load()) {
        try {
            const auto config = certificate_config();
            std::string fingerprint;
            for (const CertEntry& entry : config.first) {
                for (const std::string& path : {entry.certificate, entry.key}) {
                    fingerprint += path + ":" + std::to_string(file_mtime_ns(path)) + ";";
                }
            }
            fingerprint += "|" + config.second;
            if (fingerprint != previous) {
                reload_certificates();
                previous = fingerprint;
            }
        } catch (const std::exception& error) {
            log_line("WARNING", std::string("Recarga de certificados fallida; se conservan los anteriores: ") +
                                    error.what());
        }
        for (int i = 0; i < 120 && !stopping_.load(); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
    }
}

namespace {
// Ejecuta lego con tiempo límite, como AcmeWorker.renew del Python.
bool run_acme(const std::string& executable, const Json& entry, const std::string& root,
              const std::atomic<bool>& stopping) {
    if (!entry.get_bool("accept_tos") || entry.get_str("email").empty())
        throw std::invalid_argument("ACME requiere correo y aceptación de los términos");
    const std::string host = normalize_host(entry.get_str("host"));
    const bool is_ip = is_ip_literal(host);
    if (!is_ip) {
        bool valid = !host.empty() && host.find('.') != std::string::npos;
        for (char ch : host)
            if (!std::isalnum(static_cast<unsigned char>(ch)) && ch != '.' && ch != '-') valid = false;
        if (!valid) throw std::invalid_argument("Dominio ACME no válido");
    }
    std::string safe = host;
    std::replace(safe.begin(), safe.end(), ':', '_');
    const std::string folder = path_join(root, safe);
    make_dirs(folder);
    std::vector<std::string> args = {executable, "--path", folder, "--email", entry.get_str("email"),
                                     "--domains", host, "--accept-tos", "--http"};
    if (is_ip) args.insert(args.end(), {"--profile", "shortlived"});
    const std::string cert = path_join(path_join(folder, "certificates"), host + ".crt");
    if (file_exists(cert)) {
        args.push_back("renew");
        args.push_back("--days");
        args.push_back(is_ip ? "2" : "30");
    } else {
        args.push_back("run");
    }

    std::vector<char*> argv;
    for (auto& arg : args) argv.push_back(arg.data());
    argv.push_back(nullptr);
    const pid_t child = fork();
    if (child < 0) throw std::runtime_error("No se pudo lanzar lego");
    if (child == 0) {
        const int devnull = ::open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            dup2(devnull, 1);
            dup2(devnull, 2);
        }
        execvp(argv[0], argv.data());
        _exit(127);
    }
    const double deadline = now_monotonic() + 600;
    int status = 0;
    for (;;) {
        const pid_t done = waitpid(child, &status, WNOHANG);
        if (done == child) break;
        if (stopping.load() || now_monotonic() >= deadline) {
            ::kill(child, SIGKILL);
            waitpid(child, &status, 0);
            if (stopping.load()) return false;
            throw std::runtime_error("Operación ACME agotada");
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(250));
    }
    return WIFEXITED(status) && WEXITSTATUS(status) == 0;
}
} // namespace

void DistributionService::acme_loop() {
    std::string previous;
    while (!stopping_.load()) {
        std::string executable;
        std::string root;
        Json entries = Json::make_array();
        try {
            const Json dist = current_distribution();
            const Json acme = dist.get("acme");
            executable = acme.get_str("executable");
            if (!executable.empty() && !file_exists(executable)) executable.clear();
            root = acme.get_str("root").empty() ? path_join(state_dir_, "acme") : acme.get_str("root");
            for (const Json& entry : acme.get("entries").array)
                if (entry.get_bool("enabled")) entries.push(entry);
        } catch (...) {
            log_line("WARNING", "No se pudo recargar la configuración ACME");
        }
        const std::string current = executable + "|" + root + "|" + entries.dump();
        if (executable.empty() || current == previous) {
            for (int i = 0; i < 120 && !stopping_.load(); ++i)
                std::this_thread::sleep_for(std::chrono::milliseconds(250));
            continue;
        }
        previous = current;
        for (const Json& entry : entries.array) {
            if (stopping_.load()) return;
            try {
                run_acme(executable, entry, root, stopping_);
            } catch (const std::exception& error) {
                log_line("WARNING", std::string("Operación ACME fallida para ") +
                                        entry.get_str("host") + ": " + error.what());
            }
        }
        // Como el Python: espera 6 h, pero despierta si cambia la configuración.
        for (int i = 0; i < 1440 && !stopping_.load(); ++i) {
            std::this_thread::sleep_for(std::chrono::milliseconds(250));
            if (i % 120 == 119) {
                try {
                    const Json dist = current_distribution();
                    const Json acme = dist.get("acme");
                    Json check_entries = Json::make_array();
                    for (const Json& entry : acme.get("entries").array)
                        if (entry.get_bool("enabled")) check_entries.push(entry);
                    const std::string check = acme.get_str("executable") + "|" +
                                              (acme.get_str("root").empty()
                                                   ? path_join(state_dir_, "acme")
                                                   : acme.get_str("root")) +
                                              "|" + check_entries.dump();
                    if (check != current) break;
                } catch (...) {
                    break;
                }
            }
        }
        previous.clear();
    }
}

} // namespace srb
