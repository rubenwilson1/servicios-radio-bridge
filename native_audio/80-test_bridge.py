"""Pruebas del núcleo nativo del puente SRB (native_audio/bridge.cpp).

Se saltan automáticamente si la biblioteca srb_audio no trae las funciones
srb_bridge_* (por ejemplo, una DLL antigua), igual que el resto de pruebas
nativas conviven con el fallback Python.
"""
import ctypes
import json
import socket
import time
import unittest

import native_mixer

_lib = getattr(native_mixer, "_lib", None)
_HAS_BRIDGE = _lib is not None and hasattr(_lib, "srb_bridge_create")

_AUTH_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                            ctypes.c_char_p, ctypes.c_char_p)
_VALID = {b"alice": b"secret1", b"bob": b"secret2"}
ROOM = "A1b2C3d4E5f6G7h8"


@unittest.skipUnless(_HAS_BRIDGE, "srb_audio sin núcleo de puente nativo")
class NativeBridgeTests(unittest.TestCase):
    def setUp(self):
        lib = _lib
        self._auth = _AUTH_CB(
            lambda _u, n, p: 1 if _VALID.get(n) == p else 0)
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
        self.engine = lib.srb_bridge_create(self._auth, None)
        self.assertTrue(self.engine)
        self.assertEqual(lib.srb_bridge_listen(self.engine, b"127.0.0.1", 0), 1)
        self.port = lib.srb_bridge_port(self.engine)
        self.assertGreater(self.port, 0)

    def tearDown(self):
        _lib.srb_bridge_stop(self.engine)
        _lib.srb_bridge_destroy(self.engine)

    def _client(self, payload):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(payload + b"\n")
        return sock

    def _join(self, user, password, room=ROOM, role="send"):
        return self._client(json.dumps({
            "user": user, "password": password, "room": room,
            "role": role}).encode())

    def _snapshot(self):
        size = _lib.srb_bridge_snapshot(self.engine, None, 0)
        buffer = ctypes.create_string_buffer(size + 1)
        _lib.srb_bridge_snapshot(self.engine, buffer, size + 1)
        return json.loads(buffer.value.decode())

    def test_pairing_data_and_stats(self):
        tx = self._join("alice", "secret1", role="send")
        time.sleep(0.2)
        rx = self._join("bob", "secret2", role="receive")
        self.assertEqual(tx.recv(3), b"OK\n")
        self.assertEqual(rx.recv(3), b"OK\n")
        tx.sendall(b"hola-mundo")
        time.sleep(0.3)
        self.assertEqual(rx.recv(64), b"hola-mundo")
        rx.sendall(b"vuelta")
        time.sleep(0.3)
        self.assertEqual(tx.recv(64), b"vuelta")
        snap = self._snapshot()
        self.assertEqual(snap["pending"], 0)
        self.assertEqual(len(snap["connections"]), 1)
        conn = snap["connections"][0]
        self.assertEqual(conn["sent_bytes"], len(b"hola-mundo"))
        self.assertEqual(conn["received_bytes"], len(b"vuelta"))
        self.assertEqual(snap["total_bytes"], 16)
        tx.close()
        rx.close()

    def test_bad_auth_is_rejected(self):
        sock = self._join("alice", "MAL")
        self.assertEqual(sock.recv(8), b"")
        sock.close()

    def test_invalid_room_is_rejected(self):
        sock = self._join("alice", "secret1", room="corta")
        self.assertEqual(sock.recv(8), b"")
        sock.close()

    def test_duplicate_pending_role_is_rejected(self):
        room = "Z9y8X7w6V5u4T3s2"
        first = self._join("alice", "secret1", room=room, role="send")
        time.sleep(0.3)
        second = self._join("alice", "secret1", room=room, role="send")
        self.assertEqual(second.recv(8), b"")
        second.close()
        self.assertEqual(self._snapshot()["pending"], 1)
        first.close()

    def test_late_pairing_and_clean_shutdown(self):
        room = "Z9y8X7w6V5u4T3s2"
        first = self._join("alice", "secret1", room=room, role="send")
        time.sleep(0.3)
        second = self._join("bob", "secret2", room=room, role="receive")
        self.assertEqual(first.recv(3), b"OK\n")
        self.assertEqual(second.recv(3), b"OK\n")
        first.sendall(b"X" * 100)
        time.sleep(0.3)
        self.assertEqual(second.recv(100), b"X" * 100)
        first.close()
        time.sleep(0.5)
        self.assertEqual(second.recv(8), b"")
        second.close()

    def test_abandoned_pending_is_dropped(self):
        room = "Q1w2E3r4T5y6U7i8"
        pending = self._join("alice", "secret1", room=room, role="receive")
        time.sleep(0.3)
        pending.close()
        time.sleep(0.7)
        self.assertEqual(self._snapshot()["pending"], 0)


if __name__ == "__main__":
    unittest.main()
