#include "store.hpp"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <stdexcept>

#include <arpa/inet.h>
#include <openssl/rand.h>

#include "crypto.hpp"
#include "util.hpp"

namespace srb {

// ---------------------------------------------------------------------------
// Credentials (clients.json)
// ---------------------------------------------------------------------------
Credentials::Credentials(std::string root) : root_(std::move(root)), path_(path_join(root_, "clients.json")) {}

Json Credentials::read() {
    std::lock_guard<std::mutex> lock(mutex_);
    return Json::parse_file(path_, Json::make_object());
}

void Credentials::save(const Json& data) {
    std::lock_guard<std::mutex> lock(mutex_);
    make_dirs(root_);
    atomic_write(path_, data.dump(2));
}

bool Credentials::authorize_user(const std::string& name, const std::string& password) {
    if (name.empty() || password.empty()) return false;
    const Json data = read();
    const Json& entry = data.get(name);
    if (!entry.get_bool("enabled") || !entry.has("password_digest")) return false;
    std::vector<unsigned char> salt, expected;
    if (!hex_decode(entry.get_str("salt"), salt) || salt.size() != 16) return false;
    if (!hex_decode(entry.get_str("password_digest"), expected) || expected.size() != 32) return false;
    return const_time_eq(pbkdf2_sha256(password, salt, 600000), hex_encode(expected));
}

bool Credentials::authorize_distribution(const std::string& name, const std::string& password) {
    if (!authorize_user(name, password)) return false;
    const Json data = read();
    const Json& entry = data.get(name);
    return entry.get_bool("enabled") && entry.get_bool("distribution");
}

void Credentials::put_user(const std::string& name, const std::string& password) {
    const std::string clean = trim(name);
    if (clean.empty() || clean.size() > 128 || password.empty())
        throw std::invalid_argument("Usuario o contraseña inválidos");
    Json data = read();
    std::vector<unsigned char> salt(16);
    RAND_bytes(salt.data(), static_cast<int>(salt.size()));
    Json entry = data.get(clean);
    if (!entry.is_object()) entry = Json::make_object();
    entry.set("salt", Json::make_str(hex_encode(salt)));
    entry.set("password_digest", Json::make_str(pbkdf2_sha256(password, salt, 600000)));
    entry.set("enabled", Json::make_bool(true));
    entry.set("distribution", Json::make_bool(data.get(clean).get_bool("distribution")));
    data.set(clean, entry);
    save(data);
}

void Credentials::set_enabled(const std::string& name, bool enabled) {
    Json data = read();
    Json entry = data.get(name);
    if (!entry.is_object()) return;
    entry.set("enabled", Json::make_bool(enabled));
    data.set(name, entry);
    save(data);
}

void Credentials::set_distribution(const std::string& name, bool enabled) {
    Json data = read();
    Json entry = data.get(name);
    if (!entry.is_object()) return;
    entry.set("distribution", Json::make_bool(enabled));
    data.set(name, entry);
    save(data);
}

void Credentials::remove(const std::string& name) {
    Json data = read();
    if (!data.is_object()) return;
    auto& items = data.object;
    items.erase(std::remove_if(items.begin(), items.end(),
                               [&](const auto& item) { return item.first == name; }),
                items.end());
    save(data);
}

// ---------------------------------------------------------------------------
// AdminStore (panel-admin.json)
// ---------------------------------------------------------------------------
AdminStore::AdminStore(std::string root) : root_(std::move(root)), path_(path_join(root_, "panel-admin.json")) {}

Json AdminStore::read() {
    const Json data = Json::parse_file(path_, Json());
    return data.is_object() ? data : Json();
}

void AdminStore::write(const Json& data) {
    make_dirs(root_);
    atomic_write(path_, data.dump(2));
}

Json AdminStore::hash_password(const std::string& password) {
    if (password.size() < 12)
        throw std::invalid_argument("La contraseña debe tener al menos 12 caracteres");
    std::vector<unsigned char> salt(16), digest;
    RAND_bytes(salt.data(), static_cast<int>(salt.size()));
    if (!scrypt_hash(password, salt, 32768, 8, 1, digest))
        throw std::runtime_error("No se pudo derivar la contraseña");
    Json record = Json::make_object();
    record.set("salt", Json::make_str(hex_encode(salt)));
    record.set("digest", Json::make_str(hex_encode(digest)));
    record.set("n", Json::make_int(32768));
    record.set("r", Json::make_int(8));
    record.set("p", Json::make_int(1));
    return record;
}

bool AdminStore::verify_password(const std::string& password, const Json& record) {
    std::vector<unsigned char> salt, expected;
    if (!hex_decode(record.get_str("salt"), salt)) return false;
    if (!hex_decode(record.get_str("digest"), expected) || expected.empty()) return false;
    const std::int64_t n = record.get_int("n", 32768);
    const std::int64_t r = record.get_int("r", 8);
    const std::int64_t p = record.get_int("p", 1);
    std::vector<unsigned char> digest;
    if (!scrypt_hash(password, salt, static_cast<std::uint64_t>(n), static_cast<std::uint32_t>(r),
                     static_cast<std::uint32_t>(p), digest, expected.size()))
        return false;
    return const_time_eq(hex_encode(digest), hex_encode(expected));
}

std::string AdminStore::new_totp_secret() {
    std::vector<unsigned char> raw(20);
    RAND_bytes(raw.data(), static_cast<int>(raw.size()));
    return base32_encode(raw);
}

std::pair<std::vector<std::string>, Json> AdminStore::new_recovery_codes(int count) {
    std::vector<std::string> plain;
    Json records = Json::make_array();
    for (int i = 0; i < count; ++i) {
        const std::string code = random_hex(2) + "-" + random_hex(2) + "-" + random_hex(2);
        plain.push_back(code);
        std::vector<unsigned char> salt(8);
        RAND_bytes(salt.data(), static_cast<int>(salt.size()));
        std::string salted(reinterpret_cast<const char*>(salt.data()), salt.size());
        salted += normalize_recovery(code);
        Json record = Json::make_object();
        record.set("salt", Json::make_str(hex_encode(salt)));
        record.set("digest", Json::make_str(sha256_hex(salted)));
        records.push(record);
    }
    return {plain, records};
}

std::string AdminStore::normalize_recovery(std::string code) {
    std::string out;
    for (char ch : trim(code))
        if (ch != ' ') out.push_back(static_cast<char>(std::tolower(static_cast<unsigned char>(ch))));
    return out;
}

bool AdminStore::consume_recovery(Json& admin, const std::string& code) {
    const std::string wanted = normalize_recovery(code);
    Json recovery = admin.get("recovery");
    if (!recovery.is_array()) return false;
    Json kept = Json::make_array();
    bool found = false;
    for (const Json& record : recovery.array) {
        std::vector<unsigned char> salt;
        std::string digest;
        bool matches = false;
        if (!found && hex_decode(record.get_str("salt"), salt)) {
            std::string salted(reinterpret_cast<const char*>(salt.data()), salt.size());
            salted += wanted;
            digest = sha256_hex(salted);
            matches = const_time_eq(digest, record.get_str("digest"));
        }
        if (matches) found = true;
        else kept.push(record);
    }
    if (!found) return false;
    admin.set("recovery", kept);
    return true;
}

// ---------------------------------------------------------------------------
// blocked-ips.json
// ---------------------------------------------------------------------------
namespace ip_block {

namespace {

std::string list_path(const std::string& root) { return path_join(root, "blocked-ips.json"); }

Json read_list(const std::string& root) {
    return Json::parse_file(list_path(root), Json::make_object());
}

bool parse_ip(const std::string& text, sockaddr_storage& out, int& bits) {
    std::memset(&out, 0, sizeof(out));
    std::string address = text;
    bits = -1;
    const std::size_t slash = text.find('/');
    if (slash != std::string::npos) {
        address = text.substr(0, slash);
        try {
            bits = std::stoi(text.substr(slash + 1));
        } catch (const std::exception&) {
            return false;
        }
    }
    auto* v4 = reinterpret_cast<sockaddr_in*>(&out);
    if (inet_pton(AF_INET, address.c_str(), &v4->sin_addr) == 1) {
        out.ss_family = AF_INET;
        if (bits < 0) bits = 32;
        return bits <= 32;
    }
    auto* v6 = reinterpret_cast<sockaddr_in6*>(&out);
    if (inet_pton(AF_INET6, address.c_str(), &v6->sin6_addr) == 1) {
        out.ss_family = AF_INET6;
        if (bits < 0) bits = 128;
        return bits <= 128;
    }
    return false;
}

bool ip_in_entry(const sockaddr_storage& address, const std::string& entry_ip) {
    sockaddr_storage network {};
    int bits = 0;
    if (!parse_ip(entry_ip, network, bits)) return false;
    if (network.ss_family != address.ss_family) return false;
    const int bytes = bits / 8;
    const int rest = bits % 8;
    if (address.ss_family == AF_INET) {
        const auto* a = reinterpret_cast<const sockaddr_in*>(&address);
        const auto* n = reinterpret_cast<const sockaddr_in*>(&network);
        const unsigned char* pa = reinterpret_cast<const unsigned char*>(&a->sin_addr);
        const unsigned char* pn = reinterpret_cast<const unsigned char*>(&n->sin_addr);
        if (bytes && std::memcmp(pa, pn, bytes) != 0) return false;
        if (!rest) return true;
        const unsigned char mask = static_cast<unsigned char>(0xFF << (8 - rest));
        return (pa[bytes] & mask) == (pn[bytes] & mask);
    }
    const auto* a = reinterpret_cast<const sockaddr_in6*>(&address);
    const auto* n = reinterpret_cast<const sockaddr_in6*>(&network);
    const unsigned char* pa = reinterpret_cast<const unsigned char*>(&a->sin6_addr);
    const unsigned char* pn = reinterpret_cast<const unsigned char*>(&n->sin6_addr);
    if (bytes && std::memcmp(pa, pn, bytes) != 0) return false;
    if (!rest) return true;
    const unsigned char mask = static_cast<unsigned char>(0xFF << (8 - rest));
    return (pa[bytes] & mask) == (pn[bytes] & mask);
}

std::string canonical(const sockaddr_storage& address, int bits, bool with_bits) {
    char buffer[INET6_ADDRSTRLEN] = {};
    if (address.ss_family == AF_INET) {
        const auto* v4 = reinterpret_cast<const sockaddr_in*>(&address);
        inet_ntop(AF_INET, &v4->sin_addr, buffer, sizeof(buffer));
    } else {
        const auto* v6 = reinterpret_cast<const sockaddr_in6*>(&address);
        inet_ntop(AF_INET6, &v6->sin6_addr, buffer, sizeof(buffer));
    }
    std::string out(buffer);
    if (with_bits) out += "/" + std::to_string(bits);
    return out;
}

std::mutex g_failures_mutex;
std::vector<std::pair<std::string, std::vector<double>>> g_failures;

constexpr int kAutoFailures = 10;
constexpr double kAutoWindow = 600;
constexpr double kAutoDuration = 24 * 3600;

} // namespace

std::string normalize(const std::string& text) {
    const std::string clean = trim(text);
    if (clean.empty() || clean.size() > 64) throw std::invalid_argument("Dirección no válida");
    sockaddr_storage address {};
    int bits = 0;
    if (!parse_ip(clean, address, bits)) throw std::invalid_argument("Dirección no válida");
    const bool is_network = clean.find('/') != std::string::npos;
    return canonical(address, bits, is_network);
}

Json entries(const std::string& root) {
    const Json data = read_list(root);
    const double now = now_seconds();
    Json out = Json::make_array();
    for (const Json& item : data.get("entries").array) {
        const double until = item.get("until").is_num() ? item.get("until").number : 0;
        if (until && until <= now) continue;
        out.push(item);
    }
    return out;
}

bool is_blocked(const std::string& root, const std::string& ip) {
    if (root.empty() || ip.empty()) return false;
    std::string clean = ip;
    const std::size_t zone = clean.find('%');
    if (zone != std::string::npos) clean = clean.substr(0, zone);
    sockaddr_storage address {};
    int bits = 0;
    if (!parse_ip(clean, address, bits)) return false;
    for (const Json& item : entries(root).array) {
        if (ip_in_entry(address, item.get_str("ip"))) return true;
    }
    return false;
}

void add(const std::string& root, const std::string& ip, const std::string& reason, double seconds) {
    const std::string clean = normalize(ip);
    Json data = read_list(root);
    const double now = now_seconds();
    Json kept = Json::make_array();
    for (const Json& item : data.get("entries").array) {
        const double until = item.get("until").is_num() ? item.get("until").number : 0;
        if (until && until <= now) continue;
        if (item.get_str("ip") == clean) continue;
        kept.push(item);
    }
    Json entry = Json::make_object();
    entry.set("ip", Json::make_str(clean));
    entry.set("reason", Json::make_str(reason.substr(0, 80)));
    entry.set("since", Json::make_num(now));
    if (seconds > 0) entry.set("until", Json::make_num(now + seconds));
    else entry.set("until", Json());
    kept.push(entry);
    Json out = Json::make_object();
    out.set("entries", kept);
    make_dirs(root);
    atomic_write(list_path(root), out.dump(1));
}

void remove(const std::string& root, const std::string& ip) {
    const std::string clean = normalize(ip);
    Json data = read_list(root);
    const double now = now_seconds();
    Json kept = Json::make_array();
    for (const Json& item : data.get("entries").array) {
        const double until = item.get("until").is_num() ? item.get("until").number : 0;
        if (until && until <= now) continue;
        if (item.get_str("ip") == clean) continue;
        kept.push(item);
    }
    Json out = Json::make_object();
    out.set("entries", kept);
    make_dirs(root);
    atomic_write(list_path(root), out.dump(1));
}

bool record_failure(const std::string& root, const std::string& ip) {
    if (root.empty() || ip.empty()) return false;
    std::string clean = ip;
    const std::size_t zone = clean.find('%');
    if (zone != std::string::npos) clean = clean.substr(0, zone);
    sockaddr_storage address {};
    int bits = 0;
    if (!parse_ip(clean, address, bits)) return false;
    if (address.ss_family == AF_INET) {
        const auto* v4 = reinterpret_cast<const sockaddr_in*>(&address);
        if ((ntohl(v4->sin_addr.s_addr) & 0xFF000000u) == 0x7F000000u) return false; // loopback
    } else {
        const auto* v6 = reinterpret_cast<const sockaddr_in6*>(&address);
        static const unsigned char loop6[16] = {0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,1};
        if (std::memcmp(&v6->sin6_addr, loop6, 16) == 0) return false;
    }
    const double now = now_monotonic();
    bool trigger = false;
    {
        std::lock_guard<std::mutex> lock(g_failures_mutex);
        std::vector<double>* recent = nullptr;
        for (auto& item : g_failures)
            if (item.first == clean) { recent = &item.second; break; }
        if (!recent) {
            g_failures.emplace_back(clean, std::vector<double>{});
            recent = &g_failures.back().second;
        }
        recent->erase(std::remove_if(recent->begin(), recent->end(),
                                     [&](double t) { return now - t >= kAutoWindow; }),
                      recent->end());
        recent->push_back(now);
        if (g_failures.size() > 5000) {
            g_failures.erase(std::remove_if(g_failures.begin(), g_failures.end(),
                                            [&](const auto& item) {
                                                return item.second.empty() ||
                                                       now - item.second.back() >= kAutoWindow;
                                            }),
                             g_failures.end());
        }
        if (recent->size() >= kAutoFailures) {
            trigger = true;
            g_failures.erase(std::remove_if(g_failures.begin(), g_failures.end(),
                                            [&](const auto& item) { return item.first == clean; }),
                             g_failures.end());
        }
    }
    if (trigger) {
        try {
            add(root, clean, "automático: demasiados fallos", kAutoDuration);
        } catch (...) {
            return false;
        }
        return true;
    }
    return false;
}

bool is_blocked_root_check(const std::string& block, const std::string& ip) {
    sockaddr_storage address {};
    int bits = 0;
    if (!parse_ip(ip, address, bits)) return false;
    return ip_in_entry(address, block);
}

void clear_failures_for_test() {
    std::lock_guard<std::mutex> lock(g_failures_mutex);
    g_failures.clear();
}

} // namespace ip_block

// ---------------------------------------------------------------------------
// RateLimiter
// ---------------------------------------------------------------------------
namespace {
const double kLocks[] = {60, 300, 900};
}

int RateLimiter::retry_after(const std::string& key) {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto& item : state_) {
        if (item.first == key) {
            const double left = item.second.until - now_monotonic();
            return left > 0 ? static_cast<int>(left + 0.999) : 0;
        }
    }
    return 0;
}

void RateLimiter::failure(const std::string& key) {
    std::lock_guard<std::mutex> lock(mutex_);
    Entry* entry = nullptr;
    for (auto& item : state_)
        if (item.first == key) { entry = &item.second; break; }
    if (!entry) {
        state_.emplace_back(key, Entry{});
        entry = &state_.back().second;
    }
    entry->fails += 1;
    if (entry->fails >= 5) {
        entry->until = now_monotonic() + kLocks[std::min(entry->level, 2)];
        entry->level += 1;
        entry->fails = 0;
    }
    if (state_.size() > 5000) {
        const double now = now_monotonic();
        state_.erase(std::remove_if(state_.begin(), state_.end(),
                                    [&](const auto& item) {
                                        return item.second.until < now && item.second.fails == 0;
                                    }),
                     state_.end());
    }
}

void RateLimiter::success(const std::string& key) {
    std::lock_guard<std::mutex> lock(mutex_);
    state_.erase(std::remove_if(state_.begin(), state_.end(),
                                [&](const auto& item) { return item.first == key; }),
                 state_.end());
}

} // namespace srb
