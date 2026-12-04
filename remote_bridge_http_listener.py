"""Independent dual-protocol TCP listener for HTTP distribution."""
import logging
import socket
import ssl
import threading
import time

import remote_ip_block
from remote_bridge_http_tls import detect_tls, TUNNEL_PREFACE

log = logging.getLogger(__name__)


class DistributionListener:
    def __init__(self, host, port, certificates, handler, tunnel_context=None):
        self.host = host
        self.port = int(port)
        self.certificates = certificates
        self.handler = handler
        self.tunnel_context = tunnel_context
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._clients = set()
        self._workers = set()
        self._socket = None
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError("Listener already started")
        self._socket = socket.create_server((self.host, self.port), backlog=128)
        self._socket.settimeout(0.5)
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self):
        while not self._stop.is_set():
            try:
                connection, address = self._socket.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._stop.is_set():
                    log.exception("Distribution accept failed")
                break
            if remote_ip_block.is_blocked(address[0]):
                connection.close()
                continue
            worker = threading.Thread(target=self._serve, args=(connection, address), daemon=True)
            with self._lock:
                self._clients.add(connection)
                self._workers.add(worker)
            worker.start()

    def _serve(self, raw, address):
        connection = raw
        try:
            raw.settimeout(10)
            secure = detect_tls(raw)
            internal = False
            if not secure and self.tunnel_context and raw.recv(1, socket.MSG_PEEK) == b"S":
                prefix = b""
                while len(prefix) < len(TUNNEL_PREFACE):
                    part = raw.recv(len(TUNNEL_PREFACE) - len(prefix))
                    if not part:
                        raise EOFError("Incomplete tunnel preface")
                    prefix += part
                if prefix != TUNNEL_PREFACE:
                    raise ValueError("Invalid tunnel preface")
                internal = secure = True
            if secure:
                connection = (self.tunnel_context.wrap_socket(raw, server_side=True)
                              if internal else self.certificates.wrap(raw))
                with self._lock:
                    self._clients.discard(raw)
                    self._clients.add(connection)
                if self._stop.is_set():
                    return
            if internal:
                self.handler(connection, address, secure, internal=True)
            else:
                self.handler(connection, address, secure)
        except ssl.SSLError:
            log.warning("Distribution TLS negotiation failed for %s", address, exc_info=True)
        except (OSError, EOFError):
            log.debug("Distribution connection closed", exc_info=True)
        except Exception:
            log.exception("Distribution handler failed")
        finally:
            connection.close()
            raw.close()
            with self._lock:
                self._clients.discard(raw)
                self._clients.discard(connection)
                self._workers.discard(threading.current_thread())

    def stop(self):
        self._stop.set()
        if self._socket is not None:
            self._socket.close()
        if self._thread is not None:
            self._thread.join(timeout=1)
        with self._lock:
            clients = list(self._clients)
        for connection in clients:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        with self._lock:
            workers = list(self._workers)
        deadline = time.monotonic() + 2
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
