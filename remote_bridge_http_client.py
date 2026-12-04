"""Persistent outbound TLS connection for integrated server distribution."""
import logging
import hashlib
import queue
import socket
import ssl
import threading
from remote_bridge_http_tls import TUNNEL_PREFACE, TUNNEL_NAME
from remote_bridge_http_frames import TunnelFrames, CONTROL
from remote_bridge_http_origin import OriginMountFeed

log = logging.getLogger(__name__)


def discover_internal_certificate(host, port):
    # Discovery alone is not authentication; never send credentials here.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection((host, port), timeout=5) as raw:
        raw.sendall(TUNNEL_PREFACE)
        with context.wrap_socket(raw, server_hostname=TUNNEL_NAME) as connection:
            der = connection.getpeercert(binary_form=True)
    return ssl.DER_cert_to_PEM_cert(der), hashlib.sha256(der).hexdigest()


def public_tls_available(host, port):
    try:
        with socket.create_connection((host, port), timeout=5) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host):
                return True
    except OSError:
        return False


class DistributionClient:
    def __init__(self, host, port, username, password, mounts, cafile=None):
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.mounts = mounts
        self.internal = bool(cafile)
        self.context = ssl.create_default_context(cafile=cafile)
        if self.internal:
            self.context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.connection = None
        self.feed = None
        self.thread = None
        self.audio_queue = queue.Queue(maxsize=256)
        self.sender = None
        self.certificate_warning = False

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.sender = threading.Thread(target=self._send_audio, daemon=True)
        self.sender.start()

    def _run(self):
        delay = 1
        while not self.stop_event.is_set():
            raw = connection = feed = None
            try:
                raw = socket.create_connection((self.host, self.port), timeout=10)
                raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if self.internal:
                    raw.sendall(TUNNEL_PREFACE)
                connection = self.context.wrap_socket(raw, server_hostname=TUNNEL_NAME if self.internal else self.host)
                self.certificate_warning = False
                with self.lock:
                    self.connection = connection
                if self.stop_event.is_set():
                    break
                frames = TunnelFrames(connection)
                connection.sendall(b"SRB-DISTRIBUTION/1\r\n")
                frames.send_control({"op": "login", "username": self.username,
                                     "password": self.password})
                kind, reply = frames.receive()
                if kind != CONTROL or reply.get("op") != "login_result" or reply.get("status") != 200:
                    raise PermissionError("Distribution login rejected")
                connection.settimeout(None)
                feed = OriginMountFeed(frames, self.mounts)
                with self.lock:
                    self.feed = feed
                delay = 1
                while not self.stop_event.is_set():
                    kind, message = frames.receive()
                    if kind != CONTROL:
                        raise ValueError("Unexpected origin frame")
                    if message.get("op") == "ping":
                        frames.send_control({"op": "pong"})
                    else:
                        feed.control(message)
            except ssl.SSLCertVerificationError:
                if not self.stop_event.is_set():
                    if not self.certificate_warning:
                        self.certificate_warning = True
                        try:
                            from accessibility_manager import accessibility
                            accessibility.speak_player("Certificado del puente no válido. Compruebe o renueve la confianza en distribución.", reader_only=True)
                        except Exception:
                            log.exception("No se pudo anunciar el error de certificado")
                    log.error("Certificado del puente no válido o cambiado. Compruebe o renueve la confianza desde la configuración de distribución.", exc_info=True)
            except Exception:
                if not self.stop_event.is_set():
                    log.warning("Distribution tunnel disconnected", exc_info=True)
            finally:
                with self.lock:
                    self.feed = None
                    self.connection = None
                if connection:
                    connection.close()
                if raw:
                    raw.close()
                if feed:
                    feed.close()
            if self.stop_event.wait(delay):
                break
            delay = min(delay * 2, 30)

    def enqueue(self, mount, chunk):
        with self.lock:
            feed = self.feed
        if feed is None:
            return
        try:
            self.audio_queue.put_nowait((feed, mount, bytes(chunk)))
        except queue.Full:
            # Drop the tunnel rather than stall the local encoder.
            with self.lock:
                connection = self.connection
            if connection:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _send_audio(self):
        while not self.stop_event.is_set():
            try:
                feed, mount, chunk = self.audio_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            with self.lock:
                current = self.feed
            if current is feed:
                self.publish(mount, chunk, expected_feed=feed)

    def publish(self, mount, chunk, expected_feed=None):
        with self.lock:
            feed = self.feed
            connection = self.connection
        if feed and (expected_feed is None or feed is expected_feed):
            try:
                feed.publish(mount, chunk)
            except (OSError, EOFError):
                if connection:
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

    def stop(self):
        self.stop_event.set()
        with self.lock:
            connection = self.connection
        if connection:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self.thread:
            self.thread.join(timeout=12)
        if self.sender:
            self.sender.join(timeout=2)
        while True:
            try:
                self.audio_queue.get_nowait()
            except queue.Empty:
                break
