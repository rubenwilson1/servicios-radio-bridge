// TLS del servidor nativo con OpenSSL: contextos, registro de certificados
// con SNI (como remote_bridge_http_tls.py) y certificados autofirmados.
#pragma once
#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include <openssl/ssl.h>
#include <openssl/x509.h>

namespace srb {

struct CertEntry {
    std::string host;
    std::string certificate;
    std::string key;
};

struct CertInfo {
    std::string subject;
    std::string not_after;
    std::string fingerprint;
    bool expired = false;
    bool expires_within_30_days = false;
};

// Normaliza dominio o IP como remote_bridge_http_tls.normalize_host.
// Lanza std::invalid_argument si no vale.
std::string normalize_host(const std::string& host);

// Registro de certificados con selección SNI atómica (sin cerrar conexiones).
class CertRegistry {
  public:
    // entries con cert+clave existentes; default_host puede ser vacío.
    // Lanza si un certificado no corresponde a su host configurado.
    void replace(const std::vector<CertEntry>& entries, const std::string& default_host);
    bool valid_for(const std::string& host);   // dentro de su periodo de validez
    SSL_CTX* default_context();                // nullptr si no hay ninguno
    SSL* new_connection();                     // SSL* sobre el contexto por defecto (referencia propia)
    bool empty();

  private:
    static int sni_callback(SSL* ssl, int* alert, void* arg);

    std::mutex mutex_;
    struct Held { SSL_CTX* context; };
    std::vector<std::pair<std::string, SSL_CTX*>> contexts_;
    SSL_CTX* default_ = nullptr;
    std::vector<std::pair<std::string, std::pair<double, double>>> validity_;
};

// Carga un contexto de servidor con cert+clave (TLS >= 1.2). nullptr si falla.
SSL_CTX* make_server_context(const std::string& certificate, const std::string& key);

// Autofirmado RSA-3072 (panel: SAN con el nombre, localhost y 127.0.0.1).
bool make_self_signed(const std::string& cert_path, const std::string& key_path,
                      const std::string& common_name, int days = 825);

// Contexto interno del túnel de distribución (srb-distribution.internal),
// creado bajo el directorio de estado si no existe.
SSL_CTX* internal_tunnel_context(const std::string& root);

// Información de un certificado PEM (como state.certificate_info).
bool certificate_info(const std::string& path, CertInfo& info);

// Huella SHA-256 del certificado (AA:BB:... como openssl x509 -fingerprint).
std::string cert_fingerprint_sha256(X509* cert);

} // namespace srb
