"""Framed transport shared by distribution bridge and integrated origin."""
import json
import struct
import threading
import socket
import sys

HEADER = struct.Struct("!BI")
CONTROL = 1
AUDIO = 2
MAX_CONTROL = 65536
MAX_AUDIO = 262144


def read_exact(connection, size):
    result = bytearray()
    while len(result) < size:
        chunk = connection.recv(size - len(result))
        if not chunk:
            raise EOFError("Distribution tunnel closed")
        result.extend(chunk)
    return bytes(result)


class TunnelFrames:
    def __init__(self, connection):
        self.connection = connection
        self._write_lock = threading.Lock()
        self._native = None
        if sys.platform == "win32":
            try:
                from native_mixer import NativeDistributionFrames
                self._native = NativeDistributionFrames.open(connection)
            except ImportError:
                pass

    def _send(self, kind, payload, name=b""):
        limit = MAX_CONTROL if kind == CONTROL else MAX_AUDIO
        size = len(payload) + (2 + len(name) if name else 0)
        if not payload or size > limit:
            raise ValueError("Invalid tunnel frame size")
        if not self._write_lock.acquire(timeout=10):
            self.connection.shutdown(socket.SHUT_RDWR)
            raise TimeoutError("Distribution write lock stalled")
        timer = threading.Timer(10, self._abort_write)
        timer.daemon = True
        timer.start()
        try:
            if self._native is not None:
                frame = self._native.pack(kind, name, payload)
            else:
                prefix = struct.pack("!H", len(name)) + name if name else b""
                frame = HEADER.pack(kind, size) + prefix + payload
            self.connection.sendall(frame)
        finally:
            timer.cancel()
            self._write_lock.release()

    def _abort_write(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def send_control(self, message):
        if not isinstance(message, dict):
            raise ValueError("Expected control object")
        self._send(CONTROL, json.dumps(message, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8"))

    def send_audio(self, mount, data):
        name = mount.encode("utf-8")
        if not name or len(name) > 1024 or not data:
            raise ValueError("Invalid audio frame")
        self._send(AUDIO, data, name)

    def receive(self):
        if self._native is not None:
            kind, payload = self._native.read()
            if kind == AUDIO:
                name, data = payload
                return kind, (name.decode("utf-8"), data)
            return kind, self._decode_control(payload)
        kind, size = HEADER.unpack(read_exact(self.connection, HEADER.size))
        if kind not in (CONTROL, AUDIO):
            raise ValueError("Unknown tunnel frame")
        limit = MAX_CONTROL if kind == CONTROL else MAX_AUDIO
        if not 0 < size <= limit:
            raise ValueError("Invalid tunnel frame size")
        payload = read_exact(self.connection, size)
        if kind == CONTROL:
            return kind, self._decode_control(payload)
        if len(payload) < 3:
            raise ValueError("Invalid audio frame")
        length = struct.unpack("!H", payload[:2])[0]
        if not 0 < length <= 1024 or len(payload) <= length + 2:
            raise ValueError("Invalid mount length")
        return kind, (payload[2:2+length].decode("utf-8"), payload[2+length:])


    @staticmethod
    def _decode_control(payload):
        message = json.loads(payload.decode("utf-8"))
        if not isinstance(message, dict):
            raise ValueError("Invalid control object")
        return message
