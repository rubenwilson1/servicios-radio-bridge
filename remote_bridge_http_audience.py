"""Public listener endpoint for the distribution bridge."""
import queue
import select
import ssl
import sys
from urllib.parse import urlsplit
from remote_bridge_http_tls import normalize_host
from remote_bridge_http_protocol import read_request, route_mount

REASONS = {200:"OK", 307:"Temporary Redirect", 400:"Bad Request", 401:"Unauthorized", 403:"Forbidden",
           404:"Not Found", 409:"Conflict", 503:"Service Unavailable"}


def respond(connection, status, headers=None):
    lines = [f"HTTP/1.0 {status} {REASONS.get(status, 'Error')}", "Connection: close"]
    for key, value in (headers or {}).items():
        value = str(value).replace("\r", "").replace("\n", "")
        lines.append(f"{key}: {value}")
    connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))


def serve_audience(connection, secure, registry, assigned_user=None, domains=None, certificates=None, public_port=8000):
    try:
        method, target, headers = read_request(connection)
        host = None
        authority = headers.get("host", "")
        if authority:
            if any(c.isspace() or c in "/\\@?#" for c in authority):
                raise ValueError("Invalid host")
            parsed = urlsplit("//" + authority)
            if not parsed.hostname:
                raise ValueError("Invalid host")
            port = parsed.port
            host = normalize_host(parsed.hostname)
            assigned_user = (domains or {}).get(host, assigned_user)
        username, mount = route_mount(target, assigned_user)
    except ValueError:
        respond(connection, 400)
        return
    if not secure and host and certificates and certificates.valid_for(host):
        destination = "[" + host + "]" if ":" in host else host
        respond(connection, 307, {"Location": f"https://{destination}:{public_port}{target}"})
        return
    if not secure and "authorization" in headers:
        respond(connection, 403)
        return
    session = registry.get(username)
    if session is None:
        respond(connection, 503)
        return
    listener = None
    try:
        try:
            result, listener = session.authorize(mount, {
                k: v for k, v in headers.items() if k in ("authorization", "icy-metadata")
            }, secure, head=(method == "HEAD"))
        except (queue.Empty, OSError):
            respond(connection, 503)
            return
        status = result.get("status", 503)
        if status != 200:
            respond(connection, status, {"WWW-Authenticate": 'Basic realm="Radio"'} if status == 401 and secure else {})
            return
        metaint = 8192 if headers.get('icy-metadata') == '1' else 0
        respond(connection, 200, {
            "Content-Type": result.get("content_type", "audio/mpeg"),
            "icy-name": result.get("name", ""),
            "icy-genre": result.get("genre", ""),
            "icy-br": result.get("bitrate", ""),
            "Cache-Control": "no-cache, no-store",
            "Access-Control-Allow-Origin": "*",
            **({"icy-metaint": metaint} if metaint else {})
        })
        if method == "HEAD":
            return
        connection.settimeout(10)
        native_handle = getattr(listener.audio, "handle", None)
        if native_handle:
            try:
                from remote_bridge_native import stream_available, stream_serve
                if stream_available():
                    stream_serve(connection, native_handle, metaint,
                                 lambda: session.title(mount), secure,
                                 lambda n: session.record_sent(mount, n))
                    return
            except ImportError:
                pass
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Fallo el streamer nativo; se usa el bucle Python")

        def send_payload(data):
            connection.sendall(data)
            session.record_sent(mount, len(data))
        remaining = metaint
        last_title = None
        icy = None
        if metaint and sys.platform == "win32":
            try:
                from native_mixer import NativeIcyStream
                icy = NativeIcyStream.open(metaint)
            except ImportError:
                pass
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "Fallo el streamer nativo; se usa el bucle Python")

        def get_title():
            return session.title(mount)

        while not listener.is_closed():
            try:
                chunk = listener.audio.get(timeout=1)
            except queue.Empty:
                if listener.is_closed():
                    break
                readable, _, _ = select.select([connection], [], [], 0)
                if readable:
                    try:
                        connection.settimeout(0.1)
                        if not connection.recv(1):
                            break
                        # Streaming requests do not accept further client data.
                        break
                    except (TimeoutError, ssl.SSLWantReadError):
                        pass
                    finally:
                        connection.settimeout(10)
                continue
            if not metaint:
                send_payload(chunk)
                continue
            if icy is not None:
                icy.send(chunk, send_payload, get_title)
                continue
            while chunk:
                part, chunk = chunk[:remaining], chunk[remaining:]
                send_payload(part)
                remaining -= len(part)
                if remaining == 0:
                    title = session.title(mount)
                    if title == last_title:
                        send_payload(b"\x00")
                    else:
                        clean = title.replace("'", "’").replace("\x00", "")
                        payload = ("StreamTitle='" + clean + "';").encode("utf-8")[:4080]
                        blocks = (len(payload) + 15) // 16
                        send_payload(bytes([blocks]) + payload.ljust(blocks * 16, b"\x00"))
                        last_title = title
                    remaining = metaint
    finally:
        if listener is not None:
            session.release(listener)
