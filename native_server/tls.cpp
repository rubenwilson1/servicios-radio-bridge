#include "tls.hpp"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <stdexcept>

#include <sys/stat.h>

#include <arpa/inet.h>
#include <openssl/bn.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/rand.h>
#include <openssl/rsa.h>
#include <openssl/x509v3.h>

#include "util.hpp"

namespace srb {

std::string normalize_host(const std::string& host) {
    std::string clean = trim(host);
    while (!clean.empty() && clean.back() == '.') clean.pop_back();
    if (clean.empty()) throw std::invalid_argument("Nombre de host no válido");
    // ¿IP?
    in_addr v4 {};
    in6_addr v6 {};
    if (inet_pton(AF_INET, clean.c_str(), &v4) == 1 || inet_pton(AF_INET6, clean.c_str(), &v6) == 1)
        return clean;
    // IDNA mínimo: el Python aplica idna; aquí aceptamos ASCII y validamos etiquetas.
    std::string lower = to_lower(clean);
    if (lower.size() > 253) throw std::invalid_argument("Nombre de host no válido");
    std::size_t start = 0;
    while (start <= lower.size()) {
        const std::size_t dot = lower.find('.', start);
        const std::string label = lower.substr(start, dot == std::string::npos ? dot : dot - start);
        if (label.empty() || label.size() > 63 || label.front() == '-' || label.back() == '-')
            throw std::invalid_argument("Nombre de host no válido");
        for (char ch : label)
            if (!std::isalnum(static_cast<unsigned char>(ch)) && ch != '-')
                throw std::invalid_argument("Nombre de host no válido");
        if (dot == std::string::npos) break;
        start = dot + 1;
    }
    return lower;
}

SSL_CTX* make_server_context(const std::string& certificate, const std::string& key) {
    SSL_CTX* context = SSL_CTX_new(TLS_server_method());
    if (!context) return nullptr;
    SSL_CTX_set_min_proto_version(context, TLS1_2_VERSION);
    if (SSL_CTX_use_certificate_chain_file(context, certificate.c_str()) != 1 ||
        SSL_CTX_use_PrivateKey_file(context, key.c_str(), SSL_FILETYPE_PEM) != 1 ||
        SSL_CTX_check_private_key(context) != 1) {
        SSL_CTX_free(context);
        return nullptr;
    }
    return context;
}

namespace {

bool cert_matches_host(X509* cert, const std::string& host) {
    GENERAL_NAMES* names = static_cast<GENERAL_NAMES*>(
        X509_get_ext_d2i(cert, NID_subject_alt_name, nullptr, nullptr));
    bool matched = false;
    if (names) {
        const int count = sk_GENERAL_NAME_num(names);
        for (int i = 0; i < count && !matched; ++i) {
            const GENERAL_NAME* name = sk_GENERAL_NAME_value(names, i);
            if (name->type == GEN_DNS) {
                const unsigned char* data = ASN1_STRING_get0_data(name->d.dNSName);
                std::string dns(reinterpret_cast<const char*>(data), ASN1_STRING_length(name->d.dNSName));
                dns = to_lower(dns);
                while (!dns.empty() && dns.back() == '.') dns.pop_back();
                if (dns == host) matched = true;
                else if (dns.rfind("*.", 0) == 0) {
                    // comodín de un nivel, como en el Python
                    const std::string suffix = dns.substr(1);
                    if (host.size() > suffix.size() && host.compare(host.size() - suffix.size(), suffix.size(), suffix) == 0 &&
                        std::count(host.begin(), host.end(), '.') == std::count(dns.begin(), dns.end(), '.'))
                        matched = true;
                }
            } else if (name->type == GEN_IPADD) {
                const unsigned char* data = ASN1_STRING_get0_data(name->d.iPAddress);
                const int length = ASN1_STRING_length(name->d.iPAddress);
                char buffer[INET6_ADDRSTRLEN] = {};
                if (length == 4) inet_ntop(AF_INET, data, buffer, sizeof(buffer));
                else if (length == 16) inet_ntop(AF_INET6, data, buffer, sizeof(buffer));
                if (host == buffer) matched = true;
            }
        }
        GENERAL_NAMES_free(names);
    }
    return matched;
}

void cert_validity(X509* cert, double& not_before, double& not_after) {
    auto to_epoch = [](const ASN1_TIME* when) -> double {
        struct tm parts {};
        ASN1_TIME_to_tm(when, &parts);
        return static_cast<double>(timegm(&parts));
    };
    not_before = to_epoch(X509_get0_notBefore(cert));
    not_after = to_epoch(X509_get0_notAfter(cert));
}

} // namespace

void CertRegistry::replace(const std::vector<CertEntry>& entries, const std::string& default_host) {
    std::vector<std::pair<std::string, SSL_CTX*>> contexts;
    std::vector<std::pair<std::string, std::pair<double, double>>> validity;
    for (const CertEntry& entry : entries) {
        const std::string host = normalize_host(entry.host);
        SSL_CTX* context = make_server_context(entry.certificate, entry.key);
        if (!context) {
            for (auto& item : contexts) SSL_CTX_free(item.second);
            throw std::runtime_error("No se pudo cargar el certificado de " + host);
        }
        // Comprueba que el certificado corresponde al host (como el Python).
        FILE* file = std::fopen(entry.certificate.c_str(), "r");
        X509* cert = file ? PEM_read_X509(file, nullptr, nullptr, nullptr) : nullptr;
        if (file) std::fclose(file);
        if (!cert) {
            for (auto& item : contexts) SSL_CTX_free(item.second);
            SSL_CTX_free(context);
            throw std::runtime_error("Certificado ilegible: " + entry.certificate);
        }
        const bool matched = cert_matches_host(cert, host);
        double before = 0, after = 0;
        cert_validity(cert, before, after);
        X509_free(cert);
        if (!matched) {
            for (auto& item : contexts) SSL_CTX_free(item.second);
            SSL_CTX_free(context);
            throw std::runtime_error("El certificado no corresponde al host configurado: " + host);
        }
        SSL_CTX_set_tlsext_servername_callback(context, sni_callback);
        SSL_CTX_set_tlsext_servername_arg(context, this);
        contexts.emplace_back(host, context);
        validity.emplace_back(host, std::make_pair(before, after));
    }
    SSL_CTX* fallback = nullptr;
    if (!default_host.empty()) {
        const std::string wanted = normalize_host(default_host);
        for (auto& item : contexts)
            if (item.first == wanted) { fallback = item.second; break; }
    }
    if (!fallback) {
        // El Python prefiere un contexto cuyo host sea IP literal.
        for (auto& item : contexts) {
            in_addr v4 {};
            in6_addr v6 {};
            if (inet_pton(AF_INET, item.first.c_str(), &v4) == 1 ||
                inet_pton(AF_INET6, item.first.c_str(), &v6) == 1) {
                fallback = item.second;
                break;
            }
        }
    }
    if (!fallback && !contexts.empty()) fallback = contexts.front().second;
    std::vector<std::pair<std::string, SSL_CTX*>> old;
    SSL_CTX* old_default = nullptr;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        old.swap(contexts_);
        contexts_ = std::move(contexts);
        old_default = default_;
        default_ = fallback;
        validity_ = std::move(validity);
    }
    (void)old_default;
    // Las conexiones en curso retienen su SSL*, así que liberar el ctx viejo es seguro:
    // OpenSSL cuenta referencias por SSL. Subimos la referencia en cada accept.
    for (auto& item : old) SSL_CTX_free(item.second);
}

bool CertRegistry::valid_for(const std::string& host) {
    std::string wanted;
    try {
        wanted = normalize_host(host);
    } catch (const std::invalid_argument&) {
        return false;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto& item : validity_) {
        if (item.first == wanted) {
            const double now = now_seconds();
            return item.second.first <= now && now < item.second.second;
        }
    }
    return false;
}

SSL_CTX* CertRegistry::default_context() {
    std::lock_guard<std::mutex> lock(mutex_);
    return default_;
}

SSL* CertRegistry::new_connection() {
    std::lock_guard<std::mutex> lock(mutex_);
    if (!default_) return nullptr;
    return SSL_new(default_); // SSL_new sube la referencia del contexto
}

bool CertRegistry::empty() {
    std::lock_guard<std::mutex> lock(mutex_);
    return contexts_.empty();
}

int CertRegistry::sni_callback(SSL* ssl, int* alert, void* arg) {
    auto* self = static_cast<CertRegistry*>(arg);
    const char* name = SSL_get_servername(ssl, TLSEXT_NAMETYPE_host_name);
    if (!name) return SSL_TLSEXT_ERR_OK;
    std::string wanted;
    try {
        wanted = normalize_host(name);
    } catch (const std::invalid_argument&) {
        *alert = SSL_AD_UNRECOGNIZED_NAME;
        return SSL_TLSEXT_ERR_ALERT_FATAL;
    }
    std::lock_guard<std::mutex> lock(self->mutex_);
    for (auto& item : self->contexts_) {
        if (item.first == wanted) {
            SSL_set_SSL_CTX(ssl, item.second);
            return SSL_TLSEXT_ERR_OK;
        }
    }
    *alert = SSL_AD_UNRECOGNIZED_NAME;
    return SSL_TLSEXT_ERR_ALERT_FATAL;
}

bool make_self_signed(const std::string& cert_path, const std::string& key_path,
                      const std::string& common_name, int days) {
    if (common_name.empty() || common_name.size() > 253) return false;
    for (char ch : common_name)
        if (!std::isalnum(static_cast<unsigned char>(ch)) && ch != '.' && ch != '-') return false;

    EVP_PKEY* key = EVP_RSA_gen(3072);
    if (!key) return false;
    X509* cert = X509_new();
    bool ok = cert != nullptr;
    if (ok) {
        ASN1_INTEGER_set(X509_get_serialNumber(cert), static_cast<long>(now_seconds()) & 0x7FFFFFFF);
        X509_gmtime_adj(X509_getm_notBefore(cert), -300);
        X509_gmtime_adj(X509_getm_notAfter(cert), static_cast<long>(days) * 86400);
        X509_set_pubkey(cert, key);
        X509_NAME* name = X509_get_subject_name(cert);
        X509_NAME_add_entry_by_txt(name, "CN", MBSTRING_ASC,
                                   reinterpret_cast<const unsigned char*>(common_name.c_str()), -1, -1, 0);
        X509_set_issuer_name(cert, name);
        const std::string san = "DNS:" + common_name + ",DNS:localhost,IP:127.0.0.1";
        X509V3_CTX ctx {};
        X509V3_set_ctx_nodb(&ctx);
        X509V3_set_ctx(&ctx, cert, cert, nullptr, nullptr, 0);
        X509_EXTENSION* ext = X509V3_EXT_conf_nid(nullptr, &ctx, NID_subject_alt_name, san.c_str());
        if (ext) {
            X509_add_ext(cert, ext, -1);
            X509_EXTENSION_free(ext);
        }
        ok = X509_sign(cert, key, EVP_sha256()) > 0;
    }
    if (ok) {
        make_dirs(cert_path.substr(0, cert_path.find_last_of('/')));
        FILE* kf = std::fopen(key_path.c_str(), "w");
        ok = kf && PEM_write_PrivateKey(kf, key, nullptr, nullptr, 0, nullptr, nullptr);
        if (kf) std::fclose(kf);
        FILE* cf = ok ? std::fopen(cert_path.c_str(), "w") : nullptr;
        ok = cf && PEM_write_X509(cf, cert);
        if (cf) std::fclose(cf);
        if (ok) {
            // permisos 600 en la clave
            chmod(key_path.c_str(), 0600);
        }
    }
    if (cert) X509_free(cert);
    EVP_PKEY_free(key);
    return ok;
}

SSL_CTX* internal_tunnel_context(const std::string& root) {
    make_dirs(root);
    const std::string cert = path_join(root, "distribution-tunnel.crt");
    const std::string key = path_join(root, "distribution-tunnel.key");
    if (!file_exists(cert) && !file_exists(key)) {
        if (!make_self_signed(cert, key, "srb-distribution.internal", 3650)) return nullptr;
    }
    return make_server_context(cert, key);
}

std::string cert_fingerprint_sha256(X509* cert) {
    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int size = 0;
    if (X509_digest(cert, EVP_sha256(), digest, &size) != 1) return "";
    std::string out;
    for (unsigned int i = 0; i < size; ++i) {
        char pair[4];
        std::snprintf(pair, sizeof(pair), "%02X", digest[i]);
        if (!out.empty()) out.push_back(':');
        out += pair;
    }
    return out;
}

bool certificate_info(const std::string& path, CertInfo& info) {
    FILE* file = std::fopen(path.c_str(), "r");
    if (!file) return false;
    X509* cert = PEM_read_X509(file, nullptr, nullptr, nullptr);
    std::fclose(file);
    if (!cert) return false;
    char* subject = X509_NAME_oneline(X509_get_subject_name(cert), nullptr, 0);
    info.subject = subject ? subject : "";
    OPENSSL_free(subject);
    BIO* bio = BIO_new(BIO_s_mem());
    ASN1_TIME_print(bio, X509_get0_notAfter(cert));
    char buffer[64] = {};
    const int read = BIO_read(bio, buffer, sizeof(buffer) - 1);
    if (read > 0) info.not_after.assign(buffer, static_cast<std::size_t>(read));
    BIO_free(bio);
    info.fingerprint = cert_fingerprint_sha256(cert);
    double before = 0, after = 0;
    cert_validity(cert, before, after);
    const double now = now_seconds();
    info.expired = after <= now;
    info.expires_within_30_days = after <= now + 30.0 * 86400;
    X509_free(cert);
    return true;
}

} // namespace srb
