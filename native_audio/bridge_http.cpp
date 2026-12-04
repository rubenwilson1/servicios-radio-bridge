// Servicios Radio Bridge - Fase 2: bucle de distribución de audiencia en C++.
//
// Sirve audio de una suscripción del hub nativo (srb_audience_*) a un oyente,
// con inyección de metadatos ICY idéntica a remote_bridge_http_audience.py.
// El socket puede ser plano (modo fd, todo nativo) o TLS (modo callback: las
// lecturas/escrituras cruzan a Python, que sigue siendo dueño del cifrado
// hasta la Fase 3). Sin UI, sin NVDA, mismo protocolo en el cable.
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <atomic>
#include <string>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
using srb_socket_t = SOCKET;
#define SRB_INVALID_SOCKET INVALID_SOCKET
#else
#include <cerrno>
#include <sys/socket.h>
using srb_socket_t = int;
#define SRB_INVALID_SOCKET (-1)
#endif

#if defined(_WIN32)
#define SRB_EXPORT __declspec(dllexport)
#else
#define SRB_EXPORT __attribute__((visibility("default")))
#endif

// ABI del hub de audiencia que ya vive en mixer.cpp (misma DLL).
extern "C" {
int srb_audience_take(void* listener, const unsigned char** data, std::size_t* size,
                      unsigned timeout_ms);
int srb_audience_listener_closed(void* listener);
}

namespace srb_bridge_http {

// Petición de título al dueño de la sesión (Python): rellena out/out_size con
// el título actual (puede ser vacío). Debe devolver 1; 0 aborta el stream.
using TitleProvider = int (*)(void* user_data, char* out, std::size_t capacity,
                              std::size_t* out_size);
// Envío por callback (sockets TLS): debe escribir todo o devolver 0.
using SendCallback = int (*)(void* user_data, const unsigned char* data, std::size_t size);
// Sondeo en modo callback: 1 = el cliente colgó o hay que parar, 0 = seguir.
using PollCallback = int (*)(void* user_data);

enum ServeResult {
    SERVE_CLIENT_GONE = 0,   // el oyente colgó (camino normal)
    SERVE_HUB_CLOSED = 1,    // la suscripción se cerró (overflow o cierre del hub)
    SERVE_SEND_ERROR = 2,    // fallo de envío
    SERVE_STOPPED = 3,       // stop_flag activado
    SERVE_TITLE_ERROR = 4,   // el proveedor de título falló
    SERVE_INTERNAL = -1
};

struct Sink {
    srb_socket_t fd = SRB_INVALID_SOCKET;
    SendCallback send_cb = nullptr;
    PollCallback poll_cb = nullptr;
    void* user_data = nullptr;
    std::atomic<std::uint64_t>* sent = nullptr;  // contador compartido con Python

    bool send(const unsigned char* data, std::size_t size) {
        while (size) {
            if (send_cb) {
                if (!send_cb(user_data, data, size)) return false;
                if (sent) sent->fetch_add(size);
                return true;
            }
#if defined(_WIN32)
            const int wrote = ::send(fd, reinterpret_cast<const char*>(data),
                                     static_cast<int>(size > (1 << 20) ? (1 << 20) : size), 0);
            if (wrote == SOCKET_ERROR) return false;
#else
            const ssize_t wrote = ::send(fd, data, size > (1 << 20) ? (1 << 20) : size, MSG_NOSIGNAL);
            if (wrote <= 0) return false;
#endif
            data += wrote;
            size -= static_cast<std::size_t>(wrote);
            if (sent) sent->fetch_add(static_cast<std::uint64_t>(wrote));
        }
        return true;
    }

    bool client_gone() {
        if (poll_cb) return poll_cb(user_data) != 0;
        char peek = 0;
#if defined(_WIN32)
        u_long mode = 1;
        ioctlsocket(fd, FIONBIO, &mode);
        const int got = recv(fd, &peek, 1, MSG_PEEK);
        const int error = got == SOCKET_ERROR ? WSAGetLastError() : 0;
        mode = 0;
        ioctlsocket(fd, FIONBIO, &mode);
        if (got == 0) return true;
        return got == SOCKET_ERROR && error != WSAEWOULDBLOCK;
#else
        const int got = recv(fd, &peek, 1, MSG_PEEK | MSG_DONTWAIT);
        if (got == 0) return true;
        return got < 0 && errno != EWOULDBLOCK && errno != EAGAIN;
#endif
    }
};

// Inyección ICY byte a byte, espejo de serve_audience (y de srb_icy_send):
// cada `interval` bytes de audio va un bloque: 1 byte de longitud (en
// múltiplos de 16) + "StreamTitle='...';" rellenado con ceros. Título sin
// cambios -> bloque nulo (b"\x00").
class IcyFramer {
  public:
    explicit IcyFramer(std::size_t interval) : interval_(interval), remaining_(interval) {}

    // Devuelve ServeResult: SERVE_CLIENT_GONE si todo fue bien (sigue), otro si hay que parar.
    int push(Sink& sink, TitleProvider title_cb, const unsigned char* audio, std::size_t size) {
        while (size) {
            const std::size_t part = size < remaining_ ? size : remaining_;
            if (!sink.send(audio, part)) return SERVE_SEND_ERROR;
            audio += part;
            size -= part;
            remaining_ -= part;
            if (remaining_) continue;
            if (!send_title_block(sink, title_cb)) return SERVE_SEND_ERROR;
            remaining_ = interval_;
        }
        return SERVE_CLIENT_GONE;
    }

  private:
    bool send_title_block(Sink& sink, TitleProvider title_cb) {
        char buffer[4096];
        std::size_t title_size = 0;
        if (!title_cb(sink.user_data, buffer, sizeof(buffer), &title_size)) return false;
        if (title_size > sizeof(buffer)) title_size = sizeof(buffer);
        const std::string current(buffer, title_size);
        unsigned char framed[4081] = {};
        if (!has_title_ || current != last_title_) {
            std::string label = "StreamTitle='";
            for (unsigned char ch : current) {
                if (label.size() >= 4080) break;
                if (ch == '\'') label += "\xe2\x80\x99";  // comilla tipográfica, como Python
                else if (ch) label += static_cast<char>(ch);
            }
            label += "';";
            const std::size_t count = label.size() < 4080 ? label.size() : 4080;
            framed[0] = static_cast<unsigned char>((count + 15) / 16);
            std::memcpy(framed + 1, label.data(), count);
            last_title_ = current;
            has_title_ = true;
        }
        return sink.send(framed, 1 + framed[0] * 16);
    }

    std::size_t interval_;
    std::size_t remaining_;
    bool has_title_ = false;
    std::string last_title_;
};

int serve(Sink& sink, void* hub_listener, int metaint, TitleProvider title_cb,
          const volatile int* stop_flag) {
    if (!hub_listener) return SERVE_INTERNAL;
    IcyFramer icy(static_cast<std::size_t>(metaint > 0 ? metaint : 0));
    for (;;) {
        if (stop_flag && *stop_flag) return SERVE_STOPPED;
        const unsigned char* data = nullptr;
        std::size_t size = 0;
        const int got = srb_audience_take(hub_listener, &data, &size, 1000);
        if (got < 0) return SERVE_HUB_CLOSED;
        if (got == 0) {
            if (stop_flag && *stop_flag) return SERVE_STOPPED;
            if (sink.client_gone()) return SERVE_CLIENT_GONE;
            continue;
        }
        if (metaint > 0) {
            const int state = icy.push(sink, title_cb, data, size);
            if (state != SERVE_CLIENT_GONE) return state;
        } else if (!sink.send(data, size)) {
            return sink.client_gone() ? SERVE_CLIENT_GONE : SERVE_SEND_ERROR;
        }
    }
}

}  // namespace srb_bridge_http

extern "C" {

// Socket plano: envío y detección de cierre 100% nativos.
// sent_counter y stop_flag los posee el llamador y deben vivir hasta el retorno.
SRB_EXPORT int srb_stream_serve_fd(srb_socket_t fd, void* hub_listener, int metaint,
                                   srb_bridge_http::TitleProvider title_cb, void* user_data,
                                   std::uint64_t* sent_counter, const int* stop_flag) {
    srb_bridge_http::Sink sink;
    sink.fd = fd;
    sink.user_data = user_data;
    sink.sent = reinterpret_cast<std::atomic<std::uint64_t>*>(sent_counter);
    return srb_bridge_http::serve(sink, hub_listener, metaint, title_cb,
                                  reinterpret_cast<const volatile int*>(stop_flag));
}

// Socket TLS: los envíos y el sondeo de cierre cruzan a Python (dueño del cifrado).
SRB_EXPORT int srb_stream_serve_cb(void* hub_listener, int metaint,
                                   srb_bridge_http::SendCallback send_cb,
                                   srb_bridge_http::PollCallback poll_cb,
                                   srb_bridge_http::TitleProvider title_cb, void* user_data,
                                   std::uint64_t* sent_counter, const int* stop_flag) {
    if (!send_cb || !poll_cb) return srb_bridge_http::SERVE_INTERNAL;
    srb_bridge_http::Sink sink;
    sink.send_cb = send_cb;
    sink.poll_cb = poll_cb;
    sink.user_data = user_data;
    sink.sent = reinterpret_cast<std::atomic<std::uint64_t>*>(sent_counter);
    return srb_bridge_http::serve(sink, hub_listener, metaint, title_cb,
                                  reinterpret_cast<const volatile int*>(stop_flag));
}

}  // extern "C"
