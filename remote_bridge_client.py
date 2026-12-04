"""Outbound bridge connection with independent outer and inner TLS."""
import socket
import json
import ssl
import hashlib
import hmac
import re
import time

def context_for_pin(pin):
    if not pin:
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context, None
    pin = pin.replace(":", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError("Huella SHA-256 inválida")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context, pin

def verify_pin(tls, pin):
    actual = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
    if not hmac.compare_digest(actual, pin):
        raise ssl.SSLError("Huella del certificado incorrecta")

class CertificateTrustRequired(ssl.SSLError):
    def __init__(self, layer, fingerprint):
        super().__init__("Certificado pendiente de confirmación")
        self.layer = layer
        self.fingerprint = fingerprint

def discovery_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context

def connect_bridge(host, port, token="", fingerprint="", room="", role="", stop_event=None, username=None, password=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", room):
        raise ValueError("Identificador de conexión inválido")
    if role not in ("send", "receive") or not username or not password:
        raise ValueError("Credenciales del puente inválidas")
    if stop_event is not None and stop_event.is_set():
        raise ConnectionAbortedError("Conexión cancelada")
    context, pin = context_for_pin(fingerprint)
    raw = socket.create_connection((host, int(port)), timeout=10)
    try:
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPALIVE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, option):
                try:
                    raw.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
                except OSError:
                    pass
        if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(raw, "ioctl"):
            raw.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 10000))
    except OSError:
        pass
    tls = None
    try:
        try:
            tls = context.wrap_socket(raw, server_hostname=host)
        except ssl.SSLCertVerificationError:
            if pin:
                raise
            raw.close()
            with socket.create_connection((host, int(port)), timeout=10) as probe:
                with discovery_context().wrap_socket(probe, server_hostname=host) as peer:
                    raise CertificateTrustRequired("puente", hashlib.sha256(peer.getpeercert(binary_form=True)).hexdigest())
        if pin:
            verify_pin(tls, pin)
        tls.sendall((json.dumps(dict(user=username, password=password, room=room, role=role)) + "\n").encode("utf-8"))
        tls.settimeout(0.5)
        response = bytearray()
        while len(response) < 3:
            if stop_event is not None and stop_event.is_set():
                raise ConnectionAbortedError('Conexión cancelada')
            try:
                block = tls.recv(3-len(response))
            except socket.timeout:
                continue
            if not block:
                raise ConnectionError("Puente desconectado")
            response.extend(block)
        if response != b"OK\n":
            raise ConnectionError("El puente rechazó la conexión")
        tls.settimeout(10)
        return tls
    except BaseException:
        (tls or raw).close()
        raise

class InnerTLS:
    """TLS over the already encrypted bridge socket, using memory BIOs."""
    def __init__(self, tunnel, context, server_side=False, fingerprint=None, server_hostname=None):
        self.tunnel = tunnel
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        pin = None
        try:
            if not server_side:
                context, pin = context_for_pin(fingerprint or "")
                discover = not pin and not server_hostname
                if discover:
                    context = discovery_context()
            self.tls = context.wrap_bio(self.incoming, self.outgoing, server_side=server_side, server_hostname=None if server_side else server_hostname)
            self._run(self.tls.do_handshake)
            if not server_side and discover:
                raise CertificateTrustRequired("origen", hashlib.sha256(self.tls.getpeercert(binary_form=True)).hexdigest())
            if pin:
                verify_pin(self.tls, pin)
        except BaseException:
            tunnel.close()
            raise

    def _flush(self):
        while self.outgoing.pending:
            self.tunnel.sendall(self.outgoing.read())

    def _run(self, operation):
        while True:
            try:
                result = operation()
                self._flush()
                return result
            except ssl.SSLWantReadError:
                self._flush()
                block = self.tunnel.recv(65536)
                if not block:
                    raise EOFError("Túnel cerrado")
                self.incoming.write(block)
            except ssl.SSLWantWriteError:
                self._flush()

    def recv(self, size):
        return self._run(lambda: self.tls.read(size))

    def recv_into(self, buffer):
        return self._run(lambda: self.tls.read(len(buffer), buffer))

    def sendall(self, data):
        view = memoryview(data)
        while view:
            count = self._run(lambda: self.tls.write(view))
            view = view[count:]

    def settimeout(self, seconds):
        self.tunnel.settimeout(seconds)

    def close(self):
        self.tunnel.close()
