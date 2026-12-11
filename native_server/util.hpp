// Utilidades compartidas del servidor nativo: sockets, archivos atómicos,
// registros y formato. Sin dependencias fuera de POSIX + OpenSSL.
#pragma once
#include <cstdint>
#include <cstdio>
#include <memory>
#include <string>

#include <sys/socket.h>
#include <netinet/in.h>

#include <openssl/ssl.h>

namespace srb {

// ---------------------------------------------------------------------------
// Registro sencillo a stderr y a error.log del directorio de estado.
// ---------------------------------------------------------------------------
void log_open(const std::string& state_dir);
void log_line(const char* level, const std::string& message);

// ---------------------------------------------------------------------------
// Escritura atómica (tmp + rename), como state.atomic_write del panel Python.
// ---------------------------------------------------------------------------
bool atomic_write(const std::string& path, const std::string& text, unsigned mode = 0600);
bool write_file(const std::string& path, const std::string& text, unsigned mode = 0600);
std::string read_file(const std::string& path, bool* ok = nullptr);
bool file_exists(const std::string& path);
std::int64_t file_mtime_ns(const std::string& path);
bool make_dirs(const std::string& path, unsigned mode = 0700);
std::string path_join(const std::string& base, const std::string& leaf);

// ---------------------------------------------------------------------------
// Conn: flujo de bytes bidireccional, plano o TLS, con la misma interfaz.
// ---------------------------------------------------------------------------
class Conn {
  public:
    virtual ~Conn() = default;
    // Devuelve bytes leídos (0 = cerrado, -1 = error). nunca bloquea más del
    // tiempo de espera configurado con set_timeout.
    virtual long recv(void* data, std::size_t size) = 0;
    virtual bool send_all(const void* data, std::size_t size) = 0;
    virtual void shutdown() = 0;
    virtual void close() = 0;
    virtual bool secure() const = 0;
    virtual std::string peer_ip() const = 0;
    virtual void set_timeout(double seconds) = 0;
    // Sondea sin consumir: true si el otro extremo cerró o hay datos entrantes.
    virtual bool peer_gone() = 0;
};

std::unique_ptr<Conn> plain_conn(int fd);
// Envuelve un fd ya aceptado en TLS de servidor con el SSL_CTX dado.
// Devuelve nullptr si el handshake falla.
std::unique_ptr<Conn> tls_conn(int fd, SSL_CTX* context, double handshake_timeout = 10.0);
// Variante que adopta un SSL* ya creado (p. ej. del registro con SNI).
std::unique_ptr<Conn> tls_conn_adopt(int fd, SSL* ssl, double handshake_timeout = 10.0);

void close_fd(int fd);
void apply_keepalive(int fd);
void set_recv_timeout_fd(int fd, double seconds);
void set_send_timeout_fd(int fd, double seconds);

// Lee una línea terminada en LF con límite y tiempo de espera (como el
// handshake JSON del puente Python: limit=4096, 10 s).
bool read_line(Conn& conn, std::string& line, std::size_t limit = 4096);

// Lee exactamente size bytes o lanza/false.
bool read_exact(Conn& conn, std::string& out, std::size_t size);

// ---------------------------------------------------------------------------
// Varios.
// ---------------------------------------------------------------------------
std::string trim(const std::string& text);
double now_seconds();          // epoch
double now_monotonic();
std::string format_time_utc(double epoch);   // "%Y-%m-%d %H:%M:%S UTC"
std::string format_bytes(double count);      // B/KiB/MiB/GiB/TiB como el panel
std::string html_escape(const std::string& text);
std::string url_decode(const std::string& text, bool& ok);
std::string to_lower(std::string text);

// Token aleatorio estilo secrets.token_urlsafe(n) (base64url sin '=').
std::string random_token(int bytes);
std::string random_hex(int bytes);

// Dirección IP de un sockaddr_storage en texto.
std::string ip_to_string(const struct sockaddr_storage& address);

} // namespace srb
