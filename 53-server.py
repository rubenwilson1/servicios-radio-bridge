import logging
import sys
import os
import sys
import json
import time
import base64
import socket
import ssl
import datetime
import ipaddress
import queue
import threading
from collections import deque

from native_mixer import NativeAudienceHub, NativeIcyStream, pump_audience_source

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QDialogButtonBox, QListWidget, QFormLayout, QCheckBox, QLineEdit, QSpinBox, QFileDialog, QMessageBox, QComboBox
)

try:
    from accessibility_manager import accessibility
except Exception:
    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
    class _DummyAcc:
        def speak_player(self, *args, **kwargs):
            pass
    accessibility = _DummyAcc()

if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()

SERVER_CONFIG_PATH = os.path.join(os.environ.get("SRB_PROFILE_DIR") or os.environ.get("SRB_MAIN_DATA_DIR") or _BASE_DIR, "server_config.json")


def _normalize_mount(mount: str) -> str:
    m = (mount or "/stream").strip()
    return m if m.startswith("/") else "/" + m


def _guess_content_type(codec: str) -> str:
    c = (codec or "MP3").upper()
    if "OGG" in c or "VORBIS" in c or "OPUS" in c:
        return "audio/ogg"
    if "AAC" in c:
        return "audio/aacp"
    if "FLAC" in c:
        return "audio/flac"
    return "audio/mpeg"


def _is_local_host(host: str) -> bool:
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "0.0.0.0", "::1", "")


def _parse_basic_auth(headers: dict):
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return None, None
    token = auth.split(" ", 1)[1].strip()
    try:
        raw = base64.b64decode(token)
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = raw.decode("latin-1", errors="ignore")
        if ":" in decoded:
            return decoded.split(":", 1)
        return "", decoded
    except Exception:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        return None, None


class MountPointState:
    def __init__(self, mount: str, content_type="audio/mpeg", name="Radio Broadcaster",
                 genre="Variado", bitrate=128, max_listeners=100,
                 http_auth_enabled=False, http_auth_users=None):
        self.mount = _normalize_mount(mount)
        self.content_type = content_type
        self.name = name
        self.genre = genre
        self.bitrate = int(bitrate)
        self.max_listeners = max(1, int(max_listeners))
        self.http_auth_enabled = bool(http_auth_enabled)
        self.http_auth_users = dict(http_auth_users or {})
        self.title = ""
        self.source_connected = False
        self.source_socket = None
        self.bytes_received = 0
        self.started_at = None
        self.lock = threading.Lock()
        self.listeners = []
        self._python_listeners = []
        self.remote_listeners = set()
        self.distribution_sink = None
        self.audience_hub = NativeAudienceHub.open(40)
        self.burst_buffer = deque(maxlen=40)

    def check_listener_credentials(self, user, pwd) -> bool:
        if not self.http_auth_enabled:
            return True
        if user is None or pwd is None:
            return False
        expected = self.http_auth_users.get(user)
        return expected is not None and expected == pwd

    def reserve_remote_listener(self, listener_id, user=None, pwd=None, secure=False):
        with self.lock:
            if self.http_auth_enabled and (not secure or not self.check_listener_credentials(user, pwd)):
                return 403 if not secure else 401
            if listener_id in self.remote_listeners:
                return 409
            if len(self.listeners) + len(self.remote_listeners) >= self.max_listeners:
                return 503
            self.remote_listeners.add(listener_id)
            return 200

    def release_remote_listener(self, listener_id):
        with self.lock:
            self.remote_listeners.discard(listener_id)

    def add_listener(self, max_queue=80):
        with self.lock:
            if len(self.listeners) + len(self.remote_listeners) >= self.max_listeners:
                return None
            if self.audience_hub is not None and max_queue > 0:
                pending = self.audience_hub.subscribe(max_queue)
            else:
                pending = queue.Queue(maxsize=max_queue)
                for chunk in self.burst_buffer:
                    try:
                        pending.put_nowait(chunk)
                    except queue.Full:
                        break
                self._python_listeners.append(pending)
            self.listeners.append(pending)
        return pending

    def remove_listener(self, q):
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)
                if isinstance(q, queue.Queue):
                    self._python_listeners.remove(q)
                else:
                    q.close()

    def broadcast(self, chunk: bytes, source=None):
        if not chunk:
            return False
        with self.lock:
            if source is not None and self.source_socket is not source:
                return False
            self.bytes_received += len(chunk)
            self.burst_buffer.append(chunk)
            if self.audience_hub is not None:
                self.audience_hub.publish(chunk)
            dead = []
            for pending in self._python_listeners:
                try:
                    if pending.full():
                        try:
                            pending.get_nowait()
                        except queue.Empty:
                            pass
                    pending.put_nowait(chunk)
                except Exception:
                    logging.getLogger(__name__).exception("Error en el búfer de un oyente")
                    dead.append(pending)
            for pending in dead:
                self._python_listeners.remove(pending)
                self.listeners.remove(pending)

        sink = self.distribution_sink
        if sink is not None:
            sink(self, chunk)
        return True

    def listener_count(self) -> int:
        with self.lock:
            return len(self.listeners) + len(self.remote_listeners)


class ServerPortInstance:
    def __init__(self, bind_host: str, port: int):
        self.bind_host = bind_host or "0.0.0.0"
        self.port = int(port)
        self._lock = threading.Lock()
        self._mounts = {}
        self._running = False
        self._server_socket = None
        self._accept_thread = None
        self.tls_context = None
        self.tls_port = None
        self.last_error = ""

    @property
    def is_running(self) -> bool:
        return self._running

    def register_mount(self, cfg: dict) -> MountPointState:
        m_key = _normalize_mount(cfg.get("mount", "/stream"))
        max_l = max(1, int(cfg.get("max_listeners", 100) or 1))
        with self._lock:
            st = self._mounts.get(m_key)
            if st is None:
                st = MountPointState(
                    mount=m_key,
                    content_type=_guess_content_type(cfg.get("codec", "MP3")),
                    name=cfg.get("station_name", "Radio Broadcaster"),
                    genre=cfg.get("station_genre", "Variado"),
                    bitrate=cfg.get("bitrate", 128),
                    max_listeners=max_l,
                    http_auth_enabled=cfg.get("http_auth_enabled", False),
                    http_auth_users=cfg.get("http_auth_users", {}),
                )
                self._mounts[m_key] = st
            else:
                st.content_type = _guess_content_type(cfg.get("codec", "MP3"))
                st.name = cfg.get("station_name", st.name)
                st.genre = cfg.get("station_genre", st.genre)
                st.bitrate = int(cfg.get("bitrate", st.bitrate))
                st.max_listeners = max_l
                st.http_auth_enabled = bool(cfg.get("http_auth_enabled", False))
                st.http_auth_users = dict(cfg.get("http_auth_users", {}))
            return st

    def unregister_mount(self, mount: str) -> bool:
        m_key = _normalize_mount(mount)
        with self._lock:
            self._mounts.pop(m_key, None)
            return len(self._mounts) == 0

    def get_mounts(self):
        with self._lock:
            return list(self._mounts.values())

    def start(self):
        with self._lock:
            if self._running:
                return True, f"Puerto {self.port} ya activo"
            self.last_error = ""
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind((self.bind_host, self.port))
                srv.listen(64)
                srv.settimeout(1.0)
                self._server_socket = srv
                self._running = True
            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                self.last_error = str(e)
                self._running = False
                return False, f"Error abriendo puerto {self.port}: {e}"

        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        return True, f"Servidor escuchando en {self.bind_host}:{self.port}"

    def start_tls(self, cfg):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cfg["cert"], cfg["key"])
        self.tls_context = context
        self.tls_port = self.port

    def stop_tls(self):
        self.tls_context = None
        self.tls_port = None

    @staticmethod
    def _log_client_failure(addr, phase, exc):
        logger = logging.getLogger(__name__)
        if isinstance(exc, ssl.SSLEOFError):
            logger.warning("Cliente %s: cierre TLS inesperado durante %s: %s", addr, phase, exc)
        elif isinstance(exc, ssl.SSLError):
            logger.warning("Cliente %s: fallo TLS durante %s (motivo=%s): %s", addr, phase, getattr(exc, "reason", None), exc)
        elif isinstance(exc, (TimeoutError, ConnectionError)):
            logger.warning("Cliente %s: conexión interrumpida durante %s: %s", addr, phase, exc)
        else:
            logger.error("Error interno del servidor durante %s (cliente %s): %s", phase, addr, exc, exc_info=True)

    def _dispatch_client(self, conn, addr):
        phase = "identificación del protocolo"
        try:
            conn.settimeout(10)
            first = conn.recv(1, socket.MSG_PEEK)
            if not first:
                conn.close()
                return
            if first == b"\x16":
                context = self.tls_context
                if context is None:
                    conn.close()
                    return
                phase = "negociación TLS"
                conn = context.wrap_socket(conn, server_side=True)
                self._handle_client(conn, addr, listeners_only=True)
            else:
                self._handle_client(conn, addr)
        except Exception as exc:
            self._log_client_failure(addr, phase, exc)
            try:
                conn.close()
            except OSError:
                pass

    def stop(self):
        self.stop_tls()
        with self._lock:
            self._running = False
            srv = self._server_socket
            self._server_socket = None
        if srv is not None:
            try:
                srv.close()
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass
        if self._accept_thread and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=1.5)
        self._accept_thread = None

    def _accept_loop(self):
        while self._running and self._server_socket is not None:
            try:
                conn, addr = self._server_socket.accept()
                threading.Thread(target=self._dispatch_client, args=(conn, addr), daemon=True).start()
            except socket.timeout:
                continue
            except OSError as exc:
                if self._running and self._server_socket is not None:
                    logging.getLogger(__name__).exception("Error aceptando conexión en puerto %s: %s", self.port, exc)
                break
            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                print(f"Error aceptando conexión en puerto {self.port}: {e}")

    def _read_header_block(self, conn: socket.socket):
        conn.settimeout(5.0)
        buf = b""
        while b"\r\n\r\n" not in buf and b"\n\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            if b"\r\n" in buf and not buf.startswith((b"GET ", b"HEAD ", b"POST ", b"PUT ", b"SOURCE ", b"OPTIONS ")):
                return buf, b""
            if len(buf) > 16384:
                break
        if b"\r\n\r\n" in buf:
            return buf.split(b"\r\n\r\n", 1)
        if b"\n\n" in buf:
            return buf.split(b"\n\n", 1)
        return buf, b""

    def _handle_client(self, conn: socket.socket, addr, listeners_only=False):
        try:
            head, leftover = self._read_header_block(conn)
            if not head:
                conn.close()
                return

            text = head.decode("utf-8", errors="ignore")
            lines = [ln.strip("\r") for ln in text.split("\n") if ln.strip("\r")]
            if not lines:
                conn.close()
                return

            parts = lines[0].split(" ")
            if len(parts) == 1:
                if listeners_only:
                    conn.close()
                    return
                mounts = self.get_mounts()
                mount_state = mounts[0] if mounts else self.register_mount({"mount": "/stream"})
                self._handle_shoutcast_source(conn, mount_state, leftover)
                return

            method = parts[0].upper()
            path = parts[1].split("?", 1)[0] if len(parts) > 1 else "/"

            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if listeners_only and method not in ("GET", "HEAD"):
                conn.close()
                return
            if method in ("SOURCE", "PUT"):
                self._handle_icecast_source(conn, method, path, headers, leftover)
            elif method in ("GET", "HEAD"):
                if path in ("/status-json.xsl", "/status.json"):
                    self._send_status_json(conn)
                else:
                    self._handle_listener(conn, method, path, headers)
            else:
                conn.sendall(b"HTTP/1.0 405 Method Not Allowed\r\n\r\n")
                conn.close()
        except Exception as exc:
            self._log_client_failure(addr, "petición HTTP/HTTPS", exc)
            try:
                conn.close()
            except OSError:
                pass

    def _handle_icecast_source(self, conn: socket.socket, method: str, path: str, headers: dict, leftover: bytes):
        req_mount = _normalize_mount(path)
        with self._lock:
            mount_state = self._mounts.get(req_mount)
            if mount_state is None and len(self._mounts) == 1:
                mount_state = next(iter(self._mounts.values()))
        if mount_state is None:
            mount_state = self.register_mount({"mount": req_mount})

        if "content-type" in headers:
            mount_state.content_type = headers["content-type"]
        if "ice-name" in headers:
            mount_state.name = headers["ice-name"]
        if "ice-genre" in headers:
            mount_state.genre = headers["ice-genre"]
        if "ice-bitrate" in headers:
            try:
                mount_state.bitrate = int(float(headers["ice-bitrate"]))
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass

        if method == "PUT" and headers.get("expect", "").lower() == "100-continue":
            conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        else:
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")

        self._pump_source_stream(conn, mount_state, leftover)

    def _handle_shoutcast_source(self, conn: socket.socket, mount_state: MountPointState, leftover: bytes):
        conn.sendall(b"OK2\r\nicy-caps:11\r\n\r\n")
        conn.settimeout(5.0)
        buf = leftover
        while b"\r\n\r\n" not in buf and b"\n\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 8192:
                break
        if b"\r\n\r\n" in buf:
            _, audio_start = buf.split(b"\r\n\r\n", 1)
        elif b"\n\n" in buf:
            _, audio_start = buf.split(b"\n\n", 1)
        else:
            audio_start = b""
        self._pump_source_stream(conn, mount_state, audio_start)

    def _pump_source_stream(self, conn: socket.socket, mount_state: MountPointState, initial_data: bytes):
        with mount_state.lock:
            previous = mount_state.source_socket
            mount_state.source_socket = conn
            mount_state.source_connected = True
            mount_state.started_at = time.time()
        if previous is not None and previous is not conn:
            try:
                previous.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        conn.settimeout(10.0)
        try:
            def active():
                return self._running and mount_state.source_socket is conn

            def publish(data):
                return mount_state.broadcast(data, source=conn)

            if initial_data and not publish(initial_data):
                return
            if pump_audience_source(conn, active, publish):
                return
            while active():
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                if not data or not publish(data):
                    break
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        finally:
            with mount_state.lock:
                if mount_state.source_socket is conn:
                    mount_state.source_socket = None
                    mount_state.source_connected = False
            try:
                conn.close()
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass

    def _handle_listener(self, conn: socket.socket, method: str, path: str, headers: dict):
        req_mount = _normalize_mount(path)
        with self._lock:
            mount_state = self._mounts.get(req_mount)
            if mount_state is None and req_mount == "/" and len(self._mounts) == 1:
                mount_state = next(iter(self._mounts.values()))

        if mount_state is None:
            conn.sendall(b"HTTP/1.0 404 Not Found\r\n\r\nMountpoint no encontrado\r\n")
            conn.close()
            return

        if mount_state.http_auth_enabled:
            user, pwd = _parse_basic_auth(headers)
            if not mount_state.check_listener_credentials(user, pwd):
                realm = mount_state.name.replace('"', "'")
                conn.sendall((
                    "HTTP/1.1 401 Unauthorized\r\n"
                    f'WWW-Authenticate: Basic realm="{realm}"\r\n'
                    "Content-Type: text/plain; charset=utf-8\r\n"
                    "Connection: close\r\n\r\n"
                    "Autenticacion HTTP requerida.\r\n"
                ).encode("utf-8", errors="ignore"))
                conn.close()
                return

        if mount_state.listener_count() >= mount_state.max_listeners:
            conn.sendall(
                b"HTTP/1.0 503 Service Unavailable\r\n"
                b"Content-Type: text/plain; charset=utf-8\r\n"
                b"Connection: close\r\n\r\n"
                b"Limite maximo de oyentes alcanzado.\r\n"
            )
            conn.close()
            return

        q = mount_state.add_listener() if method != "HEAD" else None
        if method != "HEAD" and q is None:
            conn.sendall(b"HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n\r\n")
            conn.close()
            return
        metaint = 8192 if headers.get("icy-metadata") == "1" else 0
        try:
            conn.sendall((
                "HTTP/1.0 200 OK\r\n"
                f"Content-Type: {mount_state.content_type}\r\n"
                "Cache-Control: no-cache, no-store\r\n"
                "Pragma: no-cache\r\n"
                "Connection: close\r\n"
                f"icy-name: {mount_state.name}\r\n"
                f"icy-genre: {mount_state.genre}\r\n"
                f"icy-br: {mount_state.bitrate}\r\n"
                + (f"icy-metaint: {metaint}\r\n" if metaint else "") +
                "Access-Control-Allow-Origin: *\r\n\r\n"
            ).encode("utf-8", errors="ignore"))

            if method == "HEAD":
                return

            remaining = metaint
            last_title = None
            icy = NativeIcyStream.open(metaint)
            conn.settimeout(10.0)

            def get_title():
                return mount_state.title

            while self._running:
                try:
                    chunk = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if not metaint:
                    conn.sendall(chunk)
                    continue
                if icy is not None:
                    icy.send(chunk, conn.sendall, get_title)
                    continue
                while chunk:
                    part, chunk = chunk[:remaining], chunk[remaining:]
                    conn.sendall(part)
                    remaining -= len(part)
                    if remaining == 0:
                        title = mount_state.title
                        if title != last_title:
                            clean = title.replace("'", "’").replace("\x00", "")
                            payload = ("StreamTitle='"+clean+"';").encode("utf-8")[:4080]
                            blocks = (len(payload)+15)//16
                            conn.sendall(bytes([blocks])+payload.ljust(blocks*16,b"\x00"))
                            last_title = title
                        else:
                            conn.sendall(b"\x00")
                        remaining = metaint
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        finally:
            mount_state.remove_listener(q)
            try:
                conn.close()
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass

    def _send_status_json(self, conn: socket.socket):
        sources = [
            {
                "mount": m.mount,
                "listenurl": f"http://127.0.0.1:{self.port}{m.mount}",
                "server_name": m.name,
                "title": m.title,
                "genre": m.genre,
                "bitrate": m.bitrate,
                "content_type": m.content_type,
                "source_connected": m.source_connected,
                "http_auth_enabled": m.http_auth_enabled,
                "listeners": m.listener_count(),
                "max_listeners": m.max_listeners,
                "bytes_received": m.bytes_received,
            }
            for m in self.get_mounts()
        ]
        payload = json.dumps({"icestats": {"source": sources}}, ensure_ascii=False).encode("utf-8")
        conn.sendall((
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Access-Control-Allow-Origin: *\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8") + payload)
        conn.close()


class IntegratedRadioServerManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._port_servers = {}
        self._encoder_configs = {}
        self._active_bindings = {}
        self.default_bind_host = "0.0.0.0"
        self.default_max_listeners = 100
        self.tls_configs = {}
        self.distribution_client = None
        self.distribution_config = {}
        self.last_error = ""
        self.load_config()

    def configure_distribution(self, config):
        clean = dict(enabled=bool(config.get("enabled")),
                     host=str(config.get("host", "")).strip(),
                     port=int(config.get("port", 8000)),
                     username=str(config.get("username", "")).strip(),
                     password=str(config.get("password", "")),
                     cafile=str(config.get("cafile", "")).strip())
        if not 1 <= clean["port"] <= 65535:
            raise ValueError("Puerto de distribución inválido")
        if clean["enabled"] and not all(clean[k] for k in ("host", "username", "password")):
            raise ValueError("Indique servidor, usuario y contraseña")
        self.distribution_config = clean
        self.save_config()
        self.stop_distribution()
        if clean["enabled"] and self.is_running:
            self.ensure_distribution()

    def ensure_distribution(self):
        cfg = self.distribution_config
        if cfg.get("enabled") and self.distribution_client is None:
            try:
                self.start_distribution(cfg["host"], cfg.get("port", 8000),
                                        cfg["username"], cfg["password"], cfg.get("cafile") or None)
            except Exception:
                logging.getLogger(__name__).exception("Error iniciando distribución remota")

    def distribution_mounts(self):
        with self._lock:
            servers = list(self._port_servers.values())
        mounts = {}
        duplicates = set()
        for server in servers:
            for mount in server.get_mounts():
                if mount.mount in mounts:
                    duplicates.add(mount.mount)
                mounts[mount.mount] = mount
        for name in duplicates:
            mounts.pop(name, None)
        return mounts

    def publish_distribution(self, mount, chunk):
        client = self.distribution_client
        if client is not None:
            client.enqueue(mount, chunk)

    def start_distribution(self, host, port, username, password, cafile=None):
        from remote_bridge_http_client import DistributionClient
        self.stop_distribution()
        client = DistributionClient(host, port, username, password,
                                    self.distribution_mounts, cafile)
        self.distribution_client = client
        client.start()

    def stop_distribution(self):
        client = self.distribution_client
        self.distribution_client = None
        if client is not None:
            client.stop()

    def _encoder_key(self, enc) -> str:
        eid = getattr(enc, "id", None) or getattr(enc, "uid", None)
        if eid:
            return f"id:{eid}"
        name = str(getattr(enc, "name", "") or "").strip()
        if name:
            return f"name:{name}"
        return f"addr:{getattr(enc, 'port', 8000)}:{_normalize_mount(getattr(enc, 'mount', '/stream'))}"

    def is_integrated_encoder(self, enc) -> bool:
        if enc is None:
            return False
        srv_type = str(getattr(enc, "server_type", "")).lower()
        host = str(getattr(enc, "host", ""))
        return ("integrado" in srv_type or "local" in srv_type) or _is_local_host(host)

    def get_config_for_encoder(self, enc) -> dict:
        key = self._encoder_key(enc)
        saved = dict(self._encoder_configs.get(key, {}))
        default_enabled = self.is_integrated_encoder(enc)
        enc_port = int(getattr(enc, "port", saved.get("port", 8000)) or 8000)
        enc_mount = _normalize_mount(getattr(enc, "mount", saved.get("mount", "/stream")))

        cfg = {
            "enabled": bool(getattr(enc, "integrated_server_enabled", saved.get("enabled", default_enabled))),
            "bind_host": str(getattr(enc, "integrated_bind_host", saved.get("bind_host", self.default_bind_host)) or "0.0.0.0"),
            "port": int(getattr(enc, "integrated_port", saved.get("port", enc_port)) or enc_port),
            "mount": _normalize_mount(getattr(enc, "integrated_mount", saved.get("mount", enc_mount))),
            "max_listeners": max(1, int(getattr(enc, "integrated_max_listeners", saved.get("max_listeners", self.default_max_listeners)) or 1)),
            "http_auth_enabled": bool(getattr(enc, "http_auth_enabled", saved.get("http_auth_enabled", False))),
            "http_auth_users": dict(getattr(enc, "http_auth_users", saved.get("http_auth_users", {})) or {}),
            "station_name": str(getattr(enc, "name", saved.get("station_name", "Radio Broadcaster")) or "Radio Broadcaster"),
            "station_genre": str(getattr(enc, "genre", saved.get("station_genre", "Variado")) or "Variado"),
            "codec": str(getattr(enc, "codec", saved.get("codec", "MP3")) or "MP3"),
            "bitrate": int(getattr(enc, "bitrate", saved.get("bitrate", 128)) or 128),
        }
        if not saved:
            cfg["port"] = enc_port
            cfg["mount"] = enc_mount
        return cfg

    def apply_config_to_encoder(self, enc, cfg: dict):
        key = self._encoder_key(enc)
        clean_cfg = {
            "enabled": bool(cfg.get("enabled", True)),
            "bind_host": str(cfg.get("bind_host", "0.0.0.0") or "0.0.0.0"),
            "port": int(cfg.get("port", 8000)),
            "mount": _normalize_mount(cfg.get("mount", "/stream")),
            "max_listeners": max(1, int(cfg.get("max_listeners", 100) or 1)),
            "http_auth_enabled": bool(cfg.get("http_auth_enabled", False)),
            "http_auth_users": dict(cfg.get("http_auth_users", {})),
            "station_name": str(getattr(enc, "name", "") or cfg.get("station_name", "Radio Broadcaster")),
            "station_genre": str(getattr(enc, "genre", "") or cfg.get("station_genre", "Variado")),
            "codec": str(getattr(enc, "codec", "") or cfg.get("codec", "MP3")),
            "bitrate": int(getattr(enc, "bitrate", 0) or cfg.get("bitrate", 128)),
        }
        self._encoder_configs[key] = clean_cfg

        enc.integrated_server_enabled = clean_cfg["enabled"]
        enc.integrated_bind_host = clean_cfg["bind_host"]
        enc.integrated_port = clean_cfg["port"]
        enc.integrated_mount = clean_cfg["mount"]
        enc.integrated_max_listeners = clean_cfg["max_listeners"]
        enc.http_auth_enabled = clean_cfg["http_auth_enabled"]
        enc.http_auth_users = dict(clean_cfg["http_auth_users"])

        self.save_config()
        if clean_cfg["enabled"]:
            self.start_for_encoder(enc, clean_cfg)
        else:
            self.stop_for_encoder(enc)

    def load_config(self, path: str = SERVER_CONFIG_PATH):
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.default_bind_host = str(data.get("default_bind_host", "0.0.0.0"))
            self.default_max_listeners = max(1, int(data.get("default_max_listeners", 100)))
            self.tls_configs = data.get("tls", {})
            self.distribution_config = dict(data.get("distribution", {}))
            if isinstance(data.get("encoders"), dict):
                self._encoder_configs = data["encoders"]
            from distribution_secrets import recover
            self.distribution_config["password"] = recover(self.distribution_config)
            if data.get("distribution", {}).get("password"):
                self.save_config(path)
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            print(f"Error cargando server_config.json: {e}")

    def save_config(self, path: str = SERVER_CONFIG_PATH):
        data = {
            "default_bind_host": self.default_bind_host,
            "default_max_listeners": self.default_max_listeners,
            "encoders": self._encoder_configs,
            "tls": self.tls_configs,
            "distribution": dict(self.distribution_config),
        }
        try:
            from distribution_secrets import protect
            distribution = data["distribution"]
            if "password" in distribution:
                password = distribution.pop("password")
                distribution.pop("password_dpapi", None)
                distribution.pop("password_keyring", None)
                distribution.update(protect(password, path))
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            print(f"Error guardando server_config.json: {e}")
            raise

    def start_for_encoder(self, enc, cfg_override=None):
        key = self._encoder_key(enc)
        cfg = cfg_override or self.get_config_for_encoder(enc)
        port = int(cfg["port"])
        mount = _normalize_mount(cfg["mount"])
        bind_host = cfg.get("bind_host", "0.0.0.0") or "0.0.0.0"

        old_binding = self._active_bindings.get(key)
        if old_binding and old_binding != (port, mount):
            self.stop_for_encoder(enc)

        with self._lock:
            srv = self._port_servers.get(port)
            if srv is None:
                srv = ServerPortInstance(bind_host, port)
                self._port_servers[port] = srv
            srv.register_mount(cfg).distribution_sink = self.publish_distribution
            self._active_bindings[key] = (port, mount)

        if not srv.is_running:
            ok, msg = srv.start()
            if not ok:
                self.last_error = msg
            if not ok:
                return ok, msg
        self.ensure_distribution()
        tls = self.tls_configs.get(str(port), {})
        if tls.get("enabled") and srv.tls_context is None:
            try:
                srv.start_tls(tls)
            except Exception as exc:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                self.last_error = f"HTTPS: {exc}"
                # A certificate failure must not stop the independent HTTP encoder.
                return True, f"Punto de montaje {mount} activo por HTTP; {self.last_error}"
        return True, f"Punto de montaje {mount} activo en puerto {port}"

    def start_acme_renewal(self, parent):
        import subprocess
        import re
        self._acme_results = queue.Queue()
        self._acme_busy = False
        def tick():
            while True:
                try:
                    port, original, error = self._acme_results.get_nowait()
                except queue.Empty:
                    break
                self._acme_busy = False
                if error:
                    self.last_error = "ACME: " + error
                    continue
                if self.tls_configs.get(port) != original:
                    continue
                srv = self._port_servers.get(int(port))
                if srv and srv.is_running:
                    try:
                        srv.start_tls(original)
                    except Exception as exc:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        self.last_error = str(exc)
            if self._acme_busy:
                return
            now = time.monotonic()
            if now < getattr(self, "_acme_next", 0):
                return
            self._acme_next = now + 3600
            configs = [(p, dict(c)) for p,c in self.tls_configs.items() if c.get("enabled") and c.get("acme_auto") and c.get("acme_method") == "http"]
            if not configs:
                return
            self._acme_busy = True
            def worker():
                for p,c in configs:
                    error = ""
                    try:
                        from cryptography import x509
                        host = c["domain"].encode("idna").decode("ascii").lower()
                        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
                            raise ValueError("Dominio inválido")
                        folder = os.path.join(os.path.dirname(SERVER_CONFIG_PATH), "acme", p, host)
                        expected = os.path.join(folder, "certificates", host + ".crt")
                        if os.path.normcase(c["cert"]) != os.path.normcase(expected):
                            raise ValueError("El certificado no pertenece a ACME")
                        with open(expected, "rb") as f:
                            certificate = x509.load_pem_x509_certificate(f.read())
                        if certificate.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc) <= datetime.timedelta(days=30):
                            subprocess.run([c["acme_exe"], "--path", folder, "--email", c["acme_email"], "--domains", host, "--http", "--accept-tos", "renew", "--days", "30"], check=True, timeout=600, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    except Exception as exc:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        error = str(exc)
                    self._acme_results.put((p,c,error))
            threading.Thread(target=worker, daemon=True).start()
        self._acme_timer = QTimer(parent)
        self._acme_timer.timeout.connect(tick)
        self._acme_timer.start(30000)

    def update_metadata(self, enc, title):
        with self._lock:
            binding = self._active_bindings.get(self._encoder_key(enc))
            if not binding:
                return
            port, mount = binding
            srv = self._port_servers.get(port)
            if srv:
                for state in srv.get_mounts():
                    if state.mount == mount:
                        state.title = str(title)
                        break

    def stop_for_encoder(self, enc):
        key = self._encoder_key(enc)
        binding = self._active_bindings.pop(key, None)
        if not binding:
            return
        old_port, old_mount = binding
        with self._lock:
            srv = self._port_servers.get(old_port)
            if srv is not None:
                is_empty = srv.unregister_mount(old_mount)
                if is_empty:
                    self._port_servers.pop(old_port, None)
                else:
                    srv = None
        if srv is not None:
            srv.stop()

    def ensure_running_for_encoder(self, enc):
        if enc is None:
            return False, "Encoder nulo"
        cfg = self.get_config_for_encoder(enc)
        if not (cfg["enabled"] or self.is_integrated_encoder(enc)):
            return True, "Servidor externo"
        cfg["port"] = int(getattr(enc, "port", cfg["port"]) or cfg["port"])
        cfg["mount"] = _normalize_mount(getattr(enc, "mount", cfg["mount"]) or cfg["mount"])
        cfg["max_listeners"] = max(1, int(getattr(enc, "integrated_max_listeners", cfg["max_listeners"]) or 1))
        cfg["http_auth_enabled"] = bool(getattr(enc, "http_auth_enabled", cfg["http_auth_enabled"]))
        cfg["http_auth_users"] = dict(getattr(enc, "http_auth_users", cfg["http_auth_users"]) or {})
        cfg["station_name"] = str(getattr(enc, "name", "") or cfg["station_name"])
        cfg["codec"] = str(getattr(enc, "codec", "") or cfg["codec"])
        cfg["bitrate"] = int(getattr(enc, "bitrate", 0) or cfg["bitrate"])
        cfg["enabled"] = True
        self._encoder_configs[self._encoder_key(enc)] = cfg
        self.save_config()
        return self.start_for_encoder(enc, cfg)

    def auto_start_from_encoders(self, enc_manager):
        encoders = getattr(enc_manager, "encoders", []) if enc_manager else []
        started = 0
        for enc in encoders:
            cfg = self.get_config_for_encoder(enc)
            if cfg.get("enabled"):
                ok, _ = self.start_for_encoder(enc, cfg)
                if ok:
                    started += 1
        if started:
            self.ensure_distribution()
        return started > 0, f"{started} servidor(es) iniciado(s)"

    def stop_all(self):
        self.stop_distribution()
        with self._lock:
            servers = list(self._port_servers.values())
            self._port_servers.clear()
            self._active_bindings.clear()
        for srv in servers:
            srv.stop()

    def stop(self):
        self.stop_all()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return any(s.is_running for s in self._port_servers.values())

    def get_status_summary(self):
        with self._lock:
            servers = list(self._port_servers.values())
        rows = []
        for srv in sorted(servers, key=lambda s: s.port):
            for m in srv.get_mounts():
                rows.append({
                    "port": srv.port,
                    "running": srv.is_running,
                    "mount": m.mount,
                    "url": f"http://127.0.0.1:{srv.port}{m.mount}",
                    "https_url": f"https://127.0.0.1:{srv.port}{m.mount}" if srv.tls_context else "",
                    "name": m.name,
                    "listeners": m.listener_count(),
                    "max_listeners": m.max_listeners,
                    "source_connected": m.source_connected,
                    "http_auth": m.http_auth_enabled,
                    "users_count": len(m.http_auth_users),
                })
        return rows


integrated_server = IntegratedRadioServerManager()


class IntegratedServerDialog(QDialog):
    def __init__(self, enc_manager=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Servidores Integrados Activos - Radio Broadcaster")
        self.resize(680, 420)
        self.enc_manager = enc_manager
        self.mgr = integrated_server

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Puertos y puntos de montaje activos (uno por cada Encoder configurado):"))

        self.list_mounts = QListWidget()
        layout.addWidget(self.list_mounts)

        hb = QHBoxLayout()
        btn_start = QPushButton("Iniciar Todos según Encoders")
        btn_stop = QPushButton("Detener Todos")
        btn_copy = QPushButton("Copiar URL Seleccionada")
        btn_start.clicked.connect(self._on_start_all)
        btn_stop.clicked.connect(self._on_stop_all)
        btn_copy.clicked.connect(self._on_copy_url)
        hb.addWidget(btn_start)
        hb.addWidget(btn_stop)
        hb.addWidget(btn_copy)
        layout.addLayout(hb)
        distribution = QPushButton("Configurar distribución mediante puente")
        distribution.clicked.connect(self._configure_distribution)
        layout.addWidget(distribution)

        btns = QDialogButtonBox(QDialogButtonBox.Close, Qt.Horizontal, self)
        btns.rejected.connect(self.accept)
        layout.addWidget(btns)

        self._timer = QTimer(self)
        self._timer.setInterval(10000)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start()
        self._refresh_status()

    def _configure_distribution(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Distribución mediante puente")
        form = QFormLayout(dlg)
        cfg = self.mgr.distribution_config
        enabled = QCheckBox("Activar distribución mediante puente")
        enabled.setChecked(bool(cfg.get("enabled")))
        form.addRow(enabled)
        host = QLineEdit(cfg.get("host", ""))
        port = QSpinBox()
        port.setRange(1, 65535)
        port.setValue(int(cfg.get("port", 8000)))
        username = QLineEdit(cfg.get("username", ""))
        password = QLineEdit(cfg.get("password", ""))
        password.setEchoMode(QLineEdit.Password)
        ca = QLineEdit(cfg.get("cafile", ""))
        for label, field in (("Servidor del puente", host), ("Puerto de distribución", port),
                             ("Usuario", username), ("Contraseña", password),
                             ("Certificado de confianza opcional", ca)):
            field.setAccessibleName(label)
            form.addRow(label + ":", field)
        browse = QPushButton("Examinar certificado de confianza")
        def choose():
            path, _ = QFileDialog.getOpenFileName(dlg, "Certificado de confianza", "", "Certificados (*.pem *.crt);;Todos (*)")
            if path:
                ca.setText(path)
        browse.clicked.connect(choose)
        form.addRow(browse)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Guardar")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
        renew = QPushButton("Comprobar o renovar confianza del puente")
        form.addRow(renew)
        def save(force=False):
            try:
                if enabled.isChecked():
                    from remote_bridge_http_client import discover_internal_certificate, public_tls_available
                    import hashlib
                    from pathlib import Path
                    endpoint = host.text().strip()
                    if not endpoint:
                        raise ValueError("Indique el servidor del puente")
                    folder = Path(SERVER_CONFIG_PATH).parent / "distribution-trust"
                    target = folder / (hashlib.sha256(f"{endpoint.lower()}:{port.value()}".encode()).hexdigest() + ".crt")
                    if not force and public_tls_available(endpoint, port.value()):
                        ca.clear()
                    else:
                        pem, fingerprint = discover_internal_certificate(endpoint, port.value())
                        trusted = False
                        candidates = [target]
                        if ca.text().strip():
                            candidates.append(Path(ca.text().strip()))
                        for candidate in candidates:
                            try:
                                der = ssl.PEM_cert_to_DER_cert(candidate.read_text(encoding="ascii"))
                                if hashlib.sha256(der).hexdigest() == fingerprint:
                                    trusted = True
                                    break
                            except (OSError, ValueError):
                                continue
                        if not trusted:
                            answer = QMessageBox.question(dlg, "Confirmar identidad del puente",
                                "Certificado interno recibido de " + endpoint + ".\\nSHA-256: " + fingerprint +
                                "\\nCompruebe esta huella con el administrador del puente antes de confiar. ¿Guardar certificado?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                            if answer != QMessageBox.Yes:
                                return
                        folder.mkdir(parents=True, exist_ok=True)
                        temporary = target.with_suffix(".tmp")
                        temporary.write_text(pem, encoding="ascii")
                        os.replace(temporary, target)
                        ca.setText(str(target))
                self.mgr.configure_distribution(dict(enabled=enabled.isChecked(), host=host.text(),
                    port=port.value(), username=username.text(), password=password.text(), cafile=ca.text()))
            except Exception as exc:
                QMessageBox.warning(dlg, "Distribución", str(exc))
                return
            dlg.accept()
        renew.clicked.connect(lambda: save(True))
        buttons.accepted.connect(lambda: save(False))
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        enabled.setFocus()
        dlg.exec()

    def _configure_tls(self, encoder_port=None, draft=None):
        dlg = QDialog(self)
        dlg.setWindowTitle("Configuración SSL / TLS")
        form = QFormLayout(dlg)
        source = QComboBox()
        ports = sorted({int(e.port) for e in self.enc_manager.encoders if e.server_type == "Servidor Integrado"}) if self.enc_manager else []
        if encoder_port is not None:
            ports = [encoder_port]
        if not ports:
            QMessageBox.warning(self,"SSL / TLS","Configure primero un encoder integrado.")
            return
        source.addItems([str(p) for p in ports])
        form.addRow("Puerto HTTP del servidor:",source)
        enabled = QCheckBox("Activar HTTPS")
        form.addRow(enabled)
        port = QSpinBox()
        port.setRange(1,65535)
        port.setEnabled(False)
        form.addRow("Puerto compartido HTTP y HTTPS:",port)
        cert = QLineEdit()
        key = QLineEdit()
        for label,field in (("Certificado PEM",cert),("Clave privada PEM",key)):
            form.addRow(label+":",field)
            browse = QPushButton("Examinar "+label)
            def choose(checked=False, field=field):
                path,_ = QFileDialog.getOpenFileName(dlg,"Seleccionar archivo PEM","","Archivos PEM (*.pem *.crt *.key);;Todos (*)")
                if path:
                    field.setText(path)
            browse.clicked.connect(choose)
            form.addRow(browse)
        domain = QLineEdit("localhost")
        form.addRow("Dominio o dirección IP del certificado:",domain)
        days = QSpinBox()
        days.setRange(1,825)
        days.setValue(365)
        form.addRow("Validez en días:",days)
        generate = QPushButton("Generar certificado autofirmado")
        form.addRow(generate)
        le_email = QLineEdit()
        form.addRow("Correo de Let's Encrypt:", le_email)
        le_auto = QCheckBox("Renovar automáticamente mediante HTTP-01")
        form.addRow(le_auto)
        le_exe = QLineEdit()
        form.addRow("Ruta de lego.exe (cliente ACME):", le_exe)
        le_browse = QPushButton("Examinar cliente ACME")
        def browse_acme():
            p, _ = QFileDialog.getOpenFileName(dlg, "Cliente ACME", "", "Ejecutable (lego.exe)")
            if p:
                le_exe.setText(p)
        le_browse.clicked.connect(browse_acme)
        form.addRow(le_browse)
        le_status = QLabel("HTTP-01 requiere acceso público TCP al puerto 80")
        form.addRow(le_status)
        expiry = QLabel("Sin certificado")
        form.addRow("Caducidad:", expiry)
        def show_expiry():
            try:
                from cryptography import x509
                with open(cert.text(), "rb") as f:
                    c = x509.load_pem_x509_certificate(f.read())
                expiry.setText(c.not_valid_after_utc.strftime("%d/%m/%Y %H:%M UTC"))
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                expiry.setText("Sin certificado válido")
        cert.textChanged.connect(show_expiry)
        le_button = QPushButton("Solicitar o renovar certificado Let's Encrypt")
        form.addRow(le_button)
        def request_le():
            import re
            import subprocess
            host = domain.text().strip().encode("idna").decode("ascii").lower()
            email = le_email.text().strip()
            exe = le_exe.text().strip()
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) or not email or not os.path.isfile(exe):
                QMessageBox.warning(dlg, "Let's Encrypt", "Indique dominio, correo y cliente lego.exe.")
                return
            if QMessageBox.question(dlg, "Let's Encrypt", "¿Acepta los términos del servicio de Let's Encrypt y autoriza la validación del dominio?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            folder = os.path.join(os.path.dirname(SERVER_CONFIG_PATH), "acme", str(port.value()), host)
            os.makedirs(folder, exist_ok=True)
            crt = os.path.join(folder, "certificates", host + ".crt")
            private = os.path.join(folder, "certificates", host + ".key")
            args = [exe, "--path", folder, "--email", email, "--domains", host, "--accept-tos"]
            args += ["--http"]
            args += ["renew", "--days", "30"] if os.path.isfile(crt) else ["run"]
            env = dict(os.environ)
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                    probe.bind(("0.0.0.0", 80))
            except OSError as exc:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                QMessageBox.warning(dlg, "Puerto 80", "No se puede utilizar el puerto 80: " + str(exc))
                return
            le_button.setEnabled(False)
            le_status.setText("Validando dominio y solicitando certificado...")
            result = queue.Queue()
            def worker():
                try:
                    completed = subprocess.run(args, env=env, timeout=600, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    if completed.returncode:
                        details = completed.stdout.decode("utf-8", errors="replace").strip()
                        raise RuntimeError(f"Let's Encrypt (código {completed.returncode}): {details or 'Sin detalles del cliente ACME'}")
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(crt, private)
                    result.put((True, "Certificado disponible"))
                except Exception as exc:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    result.put((False, str(exc)))
            threading.Thread(target=worker, daemon=True).start()
            timer = QTimer(dlg)
            def poll():
                try:
                    ok, msg = result.get_nowait()
                except queue.Empty:
                    return
                timer.stop()
                le_button.setEnabled(True)
                le_status.setText(msg if ok else "No se pudo obtener el certificado")
                if not ok:
                    QMessageBox.warning(dlg, "Error de Let\'s Encrypt", msg)
                if ok:
                    cert.setText(crt)
                    key.setText(private)
                    enabled.setChecked(True)
            timer.timeout.connect(poll)
            timer.start(250)
        le_button.clicked.connect(request_le)
        def load():
            cfg = draft if draft is not None else self.mgr.tls_configs.get(source.currentText(),{})
            enabled.setChecked(cfg.get("enabled",False))
            port.setValue(int(source.currentText()))
            cert.setText(cfg.get("cert",""))
            key.setText(cfg.get("key",""))
            domain.setText(cfg.get("domain", "localhost"))
            le_email.setText(cfg.get("acme_email", ""))
            le_exe.setText(cfg.get("acme_exe") or os.path.join(_BASE_DIR, "lego.exe"))
            le_auto.setChecked(cfg.get("acme_auto", False))
            show_expiry()
        source.currentIndexChanged.connect(load)
        load()
        def create():
            try:
                from cryptography import x509
                from cryptography.x509.oid import NameOID
                from cryptography.hazmat.primitives import hashes, serialization
                from cryptography.hazmat.primitives.asymmetric import rsa
                host = domain.text().strip()
                if not host:
                    raise ValueError("Introduzca un dominio o IP")
                folder = QFileDialog.getExistingDirectory(dlg,"Carpeta para guardar certificado y clave")
                if not folder:
                    return
                private = rsa.generate_private_key(public_exponent=65537,key_size=2048)
                name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,host)])
                try:
                    san = x509.IPAddress(ipaddress.ip_address(host))
                except ValueError:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    san = x509.DNSName(host.encode("idna").decode("ascii"))
                now = datetime.datetime.now(datetime.timezone.utc)
                certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key()).serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=5)).not_valid_after(now+datetime.timedelta(days=days.value())).add_extension(x509.SubjectAlternativeName([san]),critical=False).add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True).sign(private,hashes.SHA256()))
                import uuid
                stem = os.path.join(folder,"radio-"+uuid.uuid4().hex)
                with os.fdopen(os.open(stem+".key",os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as f:
                    f.write(private.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
                with open(stem+".crt","xb") as f:
                    f.write(certificate.public_bytes(serialization.Encoding.PEM))
                cert.setText(stem+".crt")
                key.setText(stem+".key")
                QMessageBox.information(dlg,"Certificado","Certificado autofirmado generado. Proteja la clave privada. Los clientes deberán confiar expresamente en el certificado.")
            except Exception as exc:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                QMessageBox.warning(dlg,"Certificado",str(exc))
        generate.clicked.connect(create)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok|QDialogButtonBox.Cancel)
        form.addRow(buttons)
        def save():
            cfg = dict(enabled=enabled.isChecked(),port=port.value(),cert=cert.text().strip(),key=key.text().strip(),domain=domain.text().strip(),acme_email=le_email.text().strip(),acme_exe=le_exe.text().strip(),acme_method="http",acme_auto=le_auto.isChecked())
            try:
                if cfg["enabled"]:
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(cfg["cert"],cfg["key"])
                if draft is not None:
                    draft.clear()
                    draft.update(cfg)
                    dlg.accept()
                    return
                srv = self.mgr._port_servers.get(int(source.currentText()))
                if srv and srv.is_running:
                    old = self.mgr.tls_configs.get(source.currentText(),{})
                    srv.stop_tls()
                    try:
                        if cfg["enabled"]:
                            srv.start_tls(cfg)
                    except Exception:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        if old.get("enabled"):
                            srv.start_tls(old)
                        raise
                self.mgr.tls_configs[source.currentText()] = cfg
                self.mgr.save_config()
                dlg.accept()
            except Exception as exc:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                QMessageBox.warning(dlg,"SSL / TLS",str(exc))
        buttons.accepted.connect(save)
        buttons.rejected.connect(dlg.reject)
        dlg.exec()

    def _refresh_status(self):
        curr = self.list_mounts.currentRow()
        old_rows = getattr(self, "_rows", [])
        selected_url = old_rows[curr]["url"] if 0 <= curr < len(old_rows) else None
        rows = self.mgr.get_status_summary()
        labels = []
        for r in rows:
            estado = "EN LÍNEA" if r["running"] else "DETENIDO"
            fuente = "Emitiendo" if r["source_connected"] else "Esperando fuente"
            auth = f"HTTP Auth: SÍ ({r['users_count']} usuarios)" if r["http_auth"] else "Pública"
            labels.append(
                f"[{estado}] {r['url']} | {r.get('https_url') or 'HTTPS desactivado'} | {r['name']} | {fuente} | "
                f"Oyentes: {r['listeners']}/{r['max_listeners']} | {auth}"
            )
        if not labels:
            labels = ["(No hay servidores integrados activos)"]
        self._rows = rows
        for index, label in enumerate(labels):
            item = self.list_mounts.item(index)
            if item is None:
                self.list_mounts.addItem(label)
            elif item.text() != label:
                item.setText(label)
        while self.list_mounts.count() > len(labels):
            self.list_mounts.takeItem(self.list_mounts.count() - 1)
        if rows:
            target = next((i for i, row in enumerate(rows) if row["url"] == selected_url), min(max(curr, 0), len(rows)-1))
            if self.list_mounts.currentRow() != target:
                self.list_mounts.setCurrentRow(target)

    def _on_start_all(self):
        self.mgr.auto_start_from_encoders(self.enc_manager)
        self._refresh_status()
        accessibility.speak_player("Servidores integrados iniciados según los encoders", interrupt=True)

    def _on_stop_all(self):
        self.mgr.stop_all()
        self._refresh_status()
        accessibility.speak_player("Servidores integrados detenidos", interrupt=True)

    def _on_copy_url(self):
        row = self.list_mounts.currentRow()
        if 0 <= row < len(getattr(self, "_rows", [])):
            url = self._rows[row]["url"]
            QApplication.clipboard().setText(url)
            accessibility.speak_player("URL copiada al portapapeles", interrupt=True)
        else:
            accessibility.speak_player("Seleccione un punto de montaje activo", interrupt=True)
