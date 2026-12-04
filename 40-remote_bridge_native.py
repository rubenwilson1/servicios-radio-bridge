"""Núcleo nativo del puente SRB (Fase 1): emparejamiento y bombeo en C++.

Carga las funciones srb_bridge_* de la misma biblioteca srb_audio que ya usa
native_mixer. Si la biblioteca no existe o no trae el núcleo del puente,
`available()` devuelve False y el servicio sigue usando el camino Python de
remote_bridge.py, sin tocar nada más.

En esta fase el núcleo nativo escucha en TCP plano: la terminación TLS sigue
siendo responsabilidad de un proxy delante (nginx, stunnel...) hasta la Fase 3.
El protocolo de emparejamiento (JSON de una línea + "OK\\n") es idéntico al de
remote_bridge.Bridge, por lo que los extremos actuales no notan la diferencia.
"""
import ctypes
import json
import logging
import time

LOG = logging.getLogger(__name__)

try:
    import native_mixer
except ImportError:  # pragma: no cover - despliegues sin el mezclador
    native_mixer = None

_AUTH_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                            ctypes.c_char_p, ctypes.c_char_p)


def _lib():
    if native_mixer is None:
        return None
    lib = getattr(native_mixer, "_lib", None)
    if lib is None or not hasattr(lib, "srb_bridge_create"):
        return None
    return lib


def available():
    """True solo si el núcleo nativo del puente está cargado y usable."""
    return _lib() is not None


class NativeBridge:
    """Emparejador nativo con la misma semántica que remote_bridge.Bridge."""

    def __init__(self, authorize_user):
        if not callable(authorize_user):
            raise ValueError("Se requiere authorize_user para el puente nativo")
        lib = _lib()
        if lib is None:
            raise RuntimeError("El núcleo nativo del puente no está disponible")
        self._lib = lib

        def _auth(_user_data, name, password):
            try:
                candidate = (name or b"").decode("utf-8", "replace")
                secret = (password or b"").decode("utf-8", "replace")
                return 1 if authorize_user(candidate, secret) else 0
            except Exception:  # la auth nunca debe tumbar el hilo nativo
                LOG.exception("Error validando credenciales del puente")
                return 0

        self._auth_cb = _AUTH_CB(_auth)  # referencia viva mientras viva el motor
        lib.srb_bridge_create.argtypes = [_AUTH_CB, ctypes.c_void_p]
        lib.srb_bridge_create.restype = ctypes.c_void_p
        lib.srb_bridge_listen.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                          ctypes.c_uint]
        lib.srb_bridge_listen.restype = ctypes.c_int
        lib.srb_bridge_port.argtypes = [ctypes.c_void_p]
        lib.srb_bridge_port.restype = ctypes.c_uint
        lib.srb_bridge_snapshot.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                            ctypes.c_size_t]
        lib.srb_bridge_snapshot.restype = ctypes.c_int
        lib.srb_bridge_stop.argtypes = [ctypes.c_void_p]
        lib.srb_bridge_stop.restype = None
        lib.srb_bridge_destroy.argtypes = [ctypes.c_void_p]
        lib.srb_bridge_destroy.restype = None
        self._engine = lib.srb_bridge_create(self._auth_cb, None)
        if not self._engine:
            raise RuntimeError("No se pudo crear el motor nativo del puente")

    def listen(self, host, port):
        ok = self._lib.srb_bridge_listen(
            self._engine, (host or "").encode("ascii", "replace"),
            int(port))
        if not ok:
            raise OSError(f"El núcleo nativo no pudo escuchar en {host}:{port}")
        return self._lib.srb_bridge_port(self._engine)

    def snapshot(self):
        size = self._lib.srb_bridge_snapshot(self._engine, None, 0)
        if size <= 0:
            return {"connections": [], "pending": 0, "total_bytes": 0}
        buffer = ctypes.create_string_buffer(size + 1)
        self._lib.srb_bridge_snapshot(self._engine, buffer, size + 1)
        return json.loads(buffer.value.decode("utf-8"))

    def stop(self):
        if self._engine:
            self._lib.srb_bridge_stop(self._engine)

    def close(self):
        if self._engine:
            self._lib.srb_bridge_stop(self._engine)
            self._lib.srb_bridge_destroy(self._engine)
            self._engine = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def serve_native(args, snapshot_interval=60.0):
    """Bucle del servicio con el núcleo nativo (TCP plano; TLS va delante).

    Mantiene el mismo contrato que remote_bridge.run: mismas credenciales,
    mismo protocolo de emparejamiento y mismo formato de snapshot.
    """
    from remote_bridge_credentials import Credentials
    credentials = Credentials(args.credentials_dir)
    with NativeBridge(credentials.authorize_user) as bridge:
        bound = bridge.listen(args.host, args.port)
        LOG.warning(
            "Puente nativo escuchando en %s:%s SIN TLS: termina TLS en un "
            "proxy delante hasta la Fase 3 del port", args.host, bound)
        try:
            while True:
                time.sleep(snapshot_interval)
                LOG.info("Puente nativo: %s", bridge.snapshot())
        except KeyboardInterrupt:
            LOG.info("Deteniendo puente nativo")


_STREAM_TITLE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
_STREAM_SEND = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t)
_STREAM_POLL = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)


def stream_available():
    """True solo si la DLL trae el streamer nativo de audiencia."""
    lib = _lib()
    return lib is not None and hasattr(lib, "srb_stream_serve_fd")


def stream_serve(connection, native_queue_handle, metaint, get_title,
                 secure, record_sent):
    """Sirve audio del hub nativo a un oyente hasta que cuelga o se cierra.

    connection: socket plano (secure=False, todo nativo) o TLS (secure=True:
    los envíos y el sondeo cruzan por callbacks y Python sigue cifrando).
    native_queue_handle: suscripción nativa del hub (srb_audience_subscribe).
    get_title(): título actual del mount (str). record_sent(n): contabilidad.
    Devuelve el código de fin (0 cliente colgó, 1 hub cerrado, 2 error de
    envío, 3 parado). La liberación del oyente sigue siendo del llamador.
    """
    lib = _lib()
    if lib is None:
        raise RuntimeError("Streamer nativo no disponible")
    u64 = ctypes.c_uint64
    keepalive = []

    def _title(user, out, capacity, out_size):
        try:
            data = (get_title() or "").encode("utf-8")[:capacity]
            ctypes.memmove(out, data, len(data))
            out_size[0] = len(data)
            return 1
        except Exception:
            LOG.exception("No se pudo obtener el título para ICY")
            return 0

    title_cb = _STREAM_TITLE(_title)
    keepalive.append(title_cb)
    counter = u64(0)
    lib.srb_stream_serve_fd.argtypes = [
        ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int, _STREAM_TITLE,
        ctypes.c_void_p, ctypes.POINTER(u64), ctypes.POINTER(ctypes.c_int)]
    lib.srb_stream_serve_fd.restype = ctypes.c_int
    lib.srb_stream_serve_cb.argtypes = [
        ctypes.c_void_p, ctypes.c_int, _STREAM_SEND, _STREAM_POLL,
        _STREAM_TITLE, ctypes.c_void_p, ctypes.POINTER(u64),
        ctypes.POINTER(ctypes.c_int)]
    lib.srb_stream_serve_cb.restype = ctypes.c_int

    if not secure:
        code = lib.srb_stream_serve_fd(
            connection.fileno(), native_queue_handle, int(metaint), title_cb,
            None, ctypes.byref(counter), None)
        if counter.value:
            record_sent(counter.value)
        return code

    import select as _select
    import ssl as _ssl

    def _send(user, data, size):
        try:
            connection.sendall(bytes(data[:size]))
            record_sent(size)
            return 1
        except OSError:
            return 0

    def _poll(user):
        try:
            readable, _, _ = _select.select([connection], [], [], 0)
            if not readable:
                return 0
            connection.settimeout(0.1)
            try:
                return 1  # un oyente en streaming no envía más datos: hay datos o cierre
            finally:
                connection.settimeout(10)
        except (OSError, _ssl.SSLError):
            return 1

    send_cb = _STREAM_SEND(_send)
    poll_cb = _STREAM_POLL(_poll)
    keepalive.extend((send_cb, poll_cb))
    return lib.srb_stream_serve_cb(
        native_queue_handle, int(metaint), send_cb, poll_cb, title_cb, None,
        ctypes.byref(counter), None)
