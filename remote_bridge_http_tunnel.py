"""Bridge-side reverse tunnel receiver."""
import socket
import threading
import time
import remote_ip_block
from remote_bridge_http_frames import TunnelFrames, CONTROL, AUDIO, read_exact
from remote_bridge_http_protocol import USER
from remote_bridge_http_sessions import OriginSession

MAGIC = b"SRB-DISTRIBUTION/1\r\n"


def receive_origin(connection, secure, credentials, registry):
    if not secure:
        raise PermissionError("Origin tunnel requires TLS")
    if read_exact(connection, len(MAGIC)) != MAGIC:
        raise ValueError("Invalid distribution handshake")
    frames = TunnelFrames(connection)
    kind, login = frames.receive()
    if kind != CONTROL or login.get("op") != "login":
        raise ValueError("Expected origin login")
    username = login.get("username")
    password = login.get("password")
    initial = credentials.read().get(username, {}) if isinstance(username, str) else {}
    if (not isinstance(username, str) or not USER.fullmatch(username)
            or username in (".", "..")
            or not credentials.authorize_distribution(username, password)):
        try:
            remote_ip_block.record_failure(connection.getpeername()[0])
        except (OSError, AttributeError, IndexError):
            pass
        frames.send_control({"op": "login_result", "status": 403})
        return
    def signature(entry):
        return (entry.get("salt"), entry.get("password_digest"),
                bool(entry.get("enabled")), bool(entry.get("distribution")))
    authenticated = signature(initial)
    if signature(credentials.read().get(username, {})) != authenticated:
        frames.send_control({"op": "login_result", "status": 403})
        return
    del password, login
    session = OriginSession(username, frames)
    try:
        registry.register(session)
    except ValueError:
        frames.send_control({"op": "login_result", "status": 409})
        return
    stop_check = threading.Event()
    last_pong = [time.monotonic()]
    def check_permission():
        while not stop_check.wait(2):
            try:
                current = credentials.read().get(username, {})
                allowed = signature(current) == authenticated and bool(current.get("enabled") and current.get("distribution"))
            except Exception:
                allowed = False
            if allowed:
                try:
                    if time.monotonic() - last_pong[0] > 30:
                        allowed = False
                    else:
                        frames.send_control({"op": "ping"})
                except OSError:
                    allowed = False
            if not allowed:
                session.close()
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
    watcher = threading.Thread(target=check_permission, daemon=True)
    watcher.start()
    try:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        frames.send_control({"op": "login_result", "status": 200})
        connection.settimeout(None)
        while not session.closed.is_set():
            kind, payload = frames.receive()
            if kind == AUDIO:
                mount, chunk = payload
                session.broadcast(mount, chunk)
            elif payload.get("op") == "authorization_result":
                session.authorization_result(payload)
            elif payload.get("op") == "metadata":
                session.metadata(payload.get("mount"), payload.get("title"))
            elif payload.get("op") == "pong":
                last_pong[0] = time.monotonic()
            else:
                raise ValueError("Unknown origin control message")
    finally:
        stop_check.set()
        registry.remove(session)
        watcher.join(timeout=3)
