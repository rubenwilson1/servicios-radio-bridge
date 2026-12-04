"""Pruebas del streamer nativo de audiencia (native_audio/bridge_http.cpp).

Se saltan si la DLL no trae srb_stream_serve_* (DLL antigua), igual que el
resto de pruebas nativas conviven con el camino Python.
"""
import ctypes
import socket
import threading
import time
import unittest

import native_mixer

_lib = getattr(native_mixer, "_lib", None)
_HAS_STREAM = _lib is not None and hasattr(_lib, "srb_stream_serve_fd")

_P, _Z, _I = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
_U64 = ctypes.c_uint64
_TITLE = ctypes.CFUNCTYPE(_I, _P, ctypes.c_void_p, _Z, ctypes.POINTER(_Z))
_SEND = ctypes.CFUNCTYPE(_I, _P, ctypes.POINTER(ctypes.c_ubyte), _Z)
_POLL = ctypes.CFUNCTYPE(_I, _P)
TITULO = b"Cancion Actual"


def _title_cb(user, out, capacity, out_size):
    out_size[0] = len(TITULO)
    ctypes.memmove(out, TITULO, len(TITULO))
    return 1


@unittest.skipUnless(_HAS_STREAM, "srb_audio sin streamer nativo de audiencia")
class NativeStreamServeTests(unittest.TestCase):
    def setUp(self):
        lib = _lib
        lib.srb_audience_create.argtypes = [_Z]
        lib.srb_audience_create.restype = _P
        lib.srb_audience_subscribe.argtypes = [_P, _Z, _I]
        lib.srb_audience_subscribe.restype = _P
        lib.srb_audience_publish.argtypes = [_P, ctypes.c_char_p, _Z]
        lib.srb_audience_publish.restype = _I
        lib.srb_audience_destroy.argtypes = [_P]
        lib.srb_stream_serve_fd.argtypes = [_I, _P, _I, _TITLE, _P,
                                            ctypes.POINTER(_U64), ctypes.POINTER(_I)]
        lib.srb_stream_serve_fd.restype = _I
        lib.srb_stream_serve_cb.argtypes = [_P, _I, _SEND, _POLL, _TITLE, _P,
                                            ctypes.POINTER(_U64), ctypes.POINTER(_I)]
        lib.srb_stream_serve_cb.restype = _I
        self.title = _TITLE(_title_cb)
        self.hub = lib.srb_audience_create(0)
        self.assertTrue(self.hub)
        self.sub = lib.srb_audience_subscribe(self.hub, 80, 1)
        self.assertTrue(self.sub)

    def tearDown(self):
        _lib.srb_audience_destroy(self.hub)

    def _publish(self, data):
        self.assertEqual(_lib.srb_audience_publish(self.hub, data, len(data)), 1)

    def test_fd_plain_flow_counter_and_hangup(self):
        left, right = socket.socketpair()
        sent = _U64(0)
        result = {}
        worker = threading.Thread(
            daemon=True,
            target=lambda: result.setdefault(
                "code", _lib.srb_stream_serve_fd(
                    right.fileno(), self.sub, 0, self.title, None,
                    ctypes.byref(sent), None)))
        worker.start()
        payload = b"A" * 10000
        self._publish(payload)
        time.sleep(0.4)
        self.assertEqual(left.recv(65536), payload)
        self.assertEqual(sent.value, len(payload))
        left.close()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["code"], 0)  # cliente colgado

    def test_fd_icy_framing_and_repeated_title(self):
        left, right = socket.socketpair()
        result = {}
        worker = threading.Thread(
            daemon=True,
            target=lambda: result.setdefault(
                "code", _lib.srb_stream_serve_fd(
                    right.fileno(), self.sub, 64, self.title, None, None, None)))
        worker.start()
        self._publish(b"B" * 64)
        time.sleep(0.4)
        datos = left.recv(65536)
        self.assertEqual(datos[:64], b"B" * 64)
        largo = datos[64]
        cuerpo = datos[65:65 + largo * 16]
        self.assertTrue(cuerpo.startswith(b"StreamTitle='Cancion Actual';"), cuerpo)
        self._publish(b"C" * 64)  # mismo titulo -> bloque nulo
        time.sleep(0.4)
        datos2 = left.recv(65536)
        self.assertEqual(datos2[64:65], b"\x00")
        left.close()
        worker.join(timeout=5)
        self.assertEqual(result["code"], 0)

    def test_fd_overflow_closes_stream(self):
        small = _lib.srb_audience_subscribe(self.hub, 4, 1)
        left, right = socket.socketpair()
        for _ in range(20):  # llena la cola pequeña y el socket
            self._publish(b"D" * 262144)
        result = {}
        worker = threading.Thread(
            daemon=True,
            target=lambda: result.setdefault(
                "code", _lib.srb_stream_serve_fd(
                    right.fileno(), small, 0, self.title, None, None, None)))
        worker.start()
        worker.join(timeout=8)
        left.close()
        self.assertFalse(worker.is_alive())
        self.assertIn(result["code"], (1, 2))  # hub cerrado o error de envio

    def test_cb_mode_and_stop_flag(self):
        buffer = bytearray()
        stop = _I(0)

        def send_cb(user, data, size):
            buffer.extend(bytes(data[:size]))
            return 1

        def poll_cb(user):
            return 1 if stop.value else 0

        send = _SEND(send_cb)
        poll = _POLL(poll_cb)
        result = {}
        worker = threading.Thread(
            daemon=True,
            target=lambda: result.setdefault(
                "code", _lib.srb_stream_serve_cb(
                    self.sub, 0, send, poll, self.title, None, None,
                    ctypes.byref(stop))))
        worker.start()
        self._publish(b"E" * 500)
        time.sleep(0.4)
        stop.value = 1
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result["code"], 3)  # parado por stop_flag
        self.assertEqual(bytes(buffer), b"E" * 500)


if __name__ == "__main__":
    unittest.main()
