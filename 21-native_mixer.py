"""Optional native mixer; NumPy remains the fallback."""
import ctypes
import os
import sys
import subprocess
import threading
import time
from contextlib import contextmanager
import queue
from pathlib import Path
import numpy as np

_FLOAT_PTR = ctypes.POINTER(ctypes.c_float)
_DOUBLE_PTR = ctypes.POINTER(ctypes.c_double)

_lib = None
if os.environ.get("SRB_NATIVE_AUDIO", "1") != "0":
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    name = "srb_audio.dll" if sys.platform == "win32" else "libsrb_audio.dylib" if sys.platform == "darwin" else "libsrb_audio.so"
    for path in (root / name, root / "native_audio" / name):
        try:
            lib = ctypes.CDLL(str(path))
            lib.srb_audio_abi.restype = ctypes.c_int
            if lib.srb_audio_abi() != 1:
                continue
            ptr = _FLOAT_PTR
            lib.srb_mix_add.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_float]
            lib.srb_mix_add.restype = None
            lib.srb_mix_envelope.argtypes = [ptr, ptr, ptr, ctypes.c_size_t]
            lib.srb_mix_envelope.restype = None
            _lib = lib
            break
        except (OSError, AttributeError):
            continue

def mix_add(dst, src, gain):
    """Return True only if the native kernel handled this block."""
    if _lib is None or dst.shape != src.shape or dst.ndim != 2 or dst.shape[1] != 2:
        return False
    if (dst.dtype != np.float32 or src.dtype != np.float32
            or not dst.flags.c_contiguous or not src.flags.c_contiguous
            or not dst.flags.aligned or not src.flags.aligned or not dst.flags.writeable):
        return False
    # Shifted overlapping views cannot be mixed safely by a forward native loop.
    if np.may_share_memory(dst, src) and dst.ctypes.data != src.ctypes.data:
        return False
    ptr = _FLOAT_PTR
    if np.isscalar(gain):
        _lib.srb_mix_add(dst.ctypes.data_as(ptr), src.ctypes.data_as(ptr), len(dst), float(gain))
        return True
    if isinstance(gain, np.ndarray) and gain.shape == (len(dst), 1) and gain.dtype == np.float32 and gain.flags.c_contiguous and gain.flags.aligned:
        if np.may_share_memory(dst, gain):
            return False
        _lib.srb_mix_envelope(dst.ctypes.data_as(ptr), src.ctypes.data_as(ptr), gain.ctypes.data_as(ptr), len(dst))
        return True
    return False

_REPLACED_PROGRAMME_SOURCES = frozenset((
    "deck_1_Principal", "deck_5_Principal B", "deck_2_Sintonías", "relay",
))


def programme_routes(blocks, routes, exclusive_hourly, preview, remote, event_source):
    """Select programme sources in insertion order, with fail-closed hardware routes."""
    fn = getattr(_lib, "srb_programme_routes", None)
    if fn is None:
        return [
            sid for sid in blocks
            if (routes is None or routes.get(sid, not sid.startswith(("mic_", "line_"))))
            and (not exclusive_hourly or sid != "relay")
            and (preview or sid != "preview")
            and (not remote or sid not in _REPLACED_PROGRAMME_SOURCES or sid == event_source)
        ]
    byte = ctypes.c_ubyte
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.POINTER(byte), ctypes.POINTER(byte), ctypes.c_size_t,
                       ctypes.c_int, ctypes.c_int, ctypes.c_int]
        fn.restype = None
        fn._srb_signature_ready = True
    roles = {
        "relay": 1 | 4, "preview": 2, "deck_1_Principal": 4,
        "deck_5_Principal B": 4, "deck_2_Sintonías": 4,
    }
    sources = (byte * len(blocks))(*(
        roles.get(sid, 0) | (8 if sid == event_source else 0)
        | (16 if routes is None or routes.get(sid, not sid.startswith(("mic_", "line_"))) else 0)
        for sid in blocks
    ))
    selected = (byte * len(blocks))()
    fn(selected, sources, len(blocks), bool(exclusive_hourly), bool(preview), bool(remote))
    return [sid for sid, include in zip(blocks, selected) if include]


class _ProgrammeMixInput(ctypes.Structure):
    _fields_ = [("samples", _FLOAT_PTR), ("envelope", _FLOAT_PTR), ("gain", ctypes.c_float)]


def mix_programme(dst, inputs):
    """Accumulate a destination in one native call, preserving source order."""
    fn = getattr(_lib, "srb_programme_mix", None)
    if fn is None:
        return False
    if (dst.ndim != 2 or dst.shape[1] != 2 or dst.dtype != np.float32
            or not dst.flags.c_contiguous or not dst.flags.aligned or not dst.flags.writeable):
        return False
    descriptors = (_ProgrammeMixInput * len(inputs))()
    for entry, (block, gain) in zip(descriptors, inputs):
        if (block.shape != dst.shape or block.dtype != np.float32
                or not block.flags.c_contiguous or not block.flags.aligned
                or np.may_share_memory(dst, block)):
            return False
        entry.samples = block.ctypes.data_as(_FLOAT_PTR)
        if np.isscalar(gain):
            entry.gain = float(gain)
        elif (isinstance(gain, np.ndarray) and gain.shape == (len(dst), 1)
              and gain.dtype == np.float32 and gain.flags.c_contiguous and gain.flags.aligned
              and not np.may_share_memory(dst, gain)):
            entry.envelope = gain.ctypes.data_as(_FLOAT_PTR)
        else:
            return False
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [_FLOAT_PTR, ctypes.c_size_t, ctypes.POINTER(_ProgrammeMixInput), ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(dst.ctypes.data_as(_FLOAT_PTR), len(dst), descriptors, len(inputs))
    return True


def resample_stereo(src, frames):
    """Native linear interpolation, or None for the existing NumPy path."""
    if _lib is None or not hasattr(_lib, "srb_resample_stereo"):
        return None
    if src.ndim != 2 or src.shape[1] != 2 or not len(src) or frames <= 0 or src.dtype != np.float32 or not src.flags.c_contiguous or not src.flags.aligned:
        return None
    # Equal-rate blocks need no interpolation, but retain independent output storage.
    if frames == len(src):
        return src.copy()
    dst = np.empty((frames, 2), dtype=np.float32)
    ptr = _FLOAT_PTR
    fn = _lib.srb_resample_stereo
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(dst.ctypes.data_as(ptr), src.ctypes.data_as(ptr), len(src), frames)
    return dst

class NativeAudioQueue:
    """Native chunk storage; synchronization remains with the master bus."""
    def __init__(self):
        if _lib is None:
            raise RuntimeError("Native audio unavailable")
        self.lib = _lib
        p = ctypes.c_void_p
        z = ctypes.c_size_t
        f = _FLOAT_PTR
        for name, args, result in (
            ("create", [], p), ("destroy", [p], None),
            ("append", [p, f, z], ctypes.c_int),
            ("frames", [p], z), ("chunks", [p], z),
            ("drop", [p], None), ("read", [p, f, z], z)):
            fn = getattr(self.lib, "srb_queue_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = args
                fn.restype = result
                fn._srb_signature_ready = True
        self.handle = self.lib.srb_queue_create()
        if not self.handle:
            raise MemoryError("Native audio queue")
        self._read_buffer = np.empty((0, 2), dtype=np.float32)

    def read_reusable(self, frames):
        """Read into this queue's worker-owned buffer; caller must consume before next call."""
        if frames < 0:
            raise ValueError("Frame count cannot be negative")
        if len(self._read_buffer) < frames:
            capacity = max(frames, len(self._read_buffer) * 2)
            self._read_buffer = np.empty((capacity, 2), dtype=np.float32)
        out = self._read_buffer if len(self._read_buffer) == frames else self._read_buffer[:frames]
        self.read_into(out)
        return out

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_queue_destroy(handle)
            self.handle = None

    @property
    def frames(self):
        return self.lib.srb_queue_frames(self.handle)

    def __len__(self):
        return self.lib.srb_queue_chunks(self.handle)

    def append(self, chunk):
        chunk = np.require(chunk, dtype=np.float32, requirements=["C", "A"])
        if chunk.ndim != 2 or chunk.shape[1] != 2:
            raise ValueError("Expected stereo audio")
        if not self.lib.srb_queue_append(self.handle, chunk.ctypes.data_as(_FLOAT_PTR), len(chunk)):
            raise MemoryError("Native audio queue append")

    def drop(self):
        self.lib.srb_queue_drop(self.handle)

    def trim(self, limit):
        fn = getattr(self.lib, "srb_queue_trim", None)
        if fn is None:
            while self.frames > limit and len(self) > 1:
                self.drop()
            return
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            fn.restype = None
            fn._srb_signature_ready = True
        fn(self.handle, max(0, limit))

    def read_into(self, out):
        """Read queued frames into a caller-owned contiguous float32 stereo array."""
        out = np.asarray(out)
        if out.dtype != np.float32 or out.ndim != 2 or out.shape[1] != 2:
            raise ValueError("Expected a float32 stereo output buffer")
        if not out.flags.c_contiguous or not out.flags.writeable or not out.flags.aligned:
            raise ValueError("Output buffer must be writable, aligned and C-contiguous")
        frames = len(out)
        if not frames:
            return 0
        done = self.lib.srb_queue_read(
            self.handle,
            out.ctypes.data_as(_FLOAT_PTR),
            frames,
        )
        if done < frames:
            out[done:].fill(0)
        return done

    def read(self, frames):
        if frames < 0:
            raise ValueError("Frame count cannot be negative")
        out = np.empty((frames, 2), dtype=np.float32)
        self.read_into(out)
        return out

_ReconnectScan = ctypes.CFUNCTYPE(ctypes.c_int)


class EncoderReconnectLoop:
    """One generation of periodic and event-triggered encoder reconnection."""

    def __init__(self):
        self.lib = None
        self.handle = None
        lib = _lib if sys.platform == "win32" else None
        if lib is not None:
            p = ctypes.c_void_p
            try:
                for name, args, result in (
                    ("create", [], p), ("destroy", [p], None),
                    ("signal", [p, ctypes.c_int], None), ("stopped", [p], ctypes.c_int),
                    ("run", [p, ctypes.c_uint, _ReconnectScan], None),
                ):
                    fn = getattr(lib, "srb_reconnect_" + name)
                    if not getattr(fn, "_srb_signature_ready", False):
                        fn.argtypes, fn.restype = args, result
                        fn._srb_signature_ready = True
                self.handle = lib.srb_reconnect_create()
            except AttributeError:
                pass
            if self.handle:
                self.lib = lib
                return
        self._changed = threading.Condition()
        self._stopped = False
        self._wake = False

    def __del__(self):
        if self.handle:
            self.lib.srb_reconnect_destroy(self.handle)

    def signal(self, stop=False):
        if self.handle:
            self.lib.srb_reconnect_signal(self.handle, stop)
        else:
            with self._changed:
                self._stopped |= stop
                self._wake = True
                self._changed.notify()

    def stopped(self):
        if self.handle:
            return bool(self.lib.srb_reconnect_stopped(self.handle))
        with self._changed:
            return self._stopped

    def run(self, scan, retry_ms=10000):
        if self.handle:
            error = None

            @_ReconnectScan
            def step():
                nonlocal error
                try:
                    scan()
                    return 1
                except BaseException as exc:
                    error = exc
                    return 0

            self.lib.srb_reconnect_run(self.handle, retry_ms, step)
            if error is not None:
                raise error
            return
        with self._changed:
            while not self._stopped:
                self._wake = False
                self._changed.release()
                try:
                    scan()
                finally:
                    self._changed.acquire()
                self._changed.wait_for(lambda: self._stopped or self._wake, retry_ms / 1000)


class RemoteRetryLoop:
    """Cancelable retry schedule for one direct or bridge audio session."""

    STOP = -1
    RETRY = 0
    CONNECTED = 1
    TRUST = 2
    DIRECT_TRUST = 6

    def __init__(self):
        self._signal = EncoderReconnectLoop()
        self._run = getattr(self._signal.lib, "srb_remote_retry_run", None) if self._signal.handle else None
        self._fallback = threading.Event() if self._run is None else None
        if self._run is not None and not getattr(self._run, "_srb_signature_ready", False):
            self._run.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                                  ctypes.c_int, _ReconnectScan]
            self._run.restype = None
            self._run._srb_signature_ready = True

    def set(self):
        if self._fallback is not None:
            self._fallback.set()
        else:
            self._signal.signal(stop=True)

    def is_set(self):
        return self._fallback.is_set() if self._fallback is not None else self._signal.stopped()

    def run(self, attempt, single_attempt=False, *, initial_ms=1000, maximum_ms=30000, trust_ms=10000):
        if self._run is not None:
            error = None

            @_ReconnectScan
            def step():
                nonlocal error
                try:
                    return attempt()
                except BaseException as exc:
                    error = exc
                    return self.STOP

            self._run(self._signal.handle, initial_ms, maximum_ms, trust_ms, single_attempt, step)
            if error is not None:
                raise error
            return
        delay = initial_ms
        while not self._fallback.is_set():
            result = attempt()
            if result < 0 or single_attempt or self._fallback.is_set():
                return
            if result & self.CONNECTED:
                delay = initial_ms
            if result & self.TRUST and self._fallback.wait(trust_ms / 1000):
                return
            if result == self.DIRECT_TRUST:
                continue
            if self._fallback.wait(delay / 1000):
                return
            delay = min(delay * 2, maximum_ms)


def stop_ffmpeg(process, timeout=2, *, try_terminate=False):
    """Stop the owned child before callers close either of its pipes."""
    fn = getattr(_lib, "srb_ffmpeg_stop", None)
    if sys.platform == "win32" and fn is not None and hasattr(process, "_handle"):
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint]
            fn.restype = ctypes.c_ulong
            fn._srb_signature_ready = True
        wait = timeout is not None
        milliseconds = min(0xffffffff - 1, max(0, round(timeout * 1000))) if wait else 0
        error = fn(int(process._handle), wait, milliseconds)
        if error == 1460:  # ERROR_TIMEOUT
            raise subprocess.TimeoutExpired(process.args, timeout)
        if error:
            raise ctypes.WinError(error)
        if wait:
            process.poll()
        return
    if try_terminate and process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=1)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()
    if timeout is not None:
        process.wait(timeout=timeout)


def encoder_handshake(sock, request, shoutcast=False):
    """Send the encoder login and receive its status through Winsock."""
    fn = getattr(_lib, "srb_encoder_handshake", None)
    if sys.platform != "win32" or fn is None:
        return None
    timeout = sock.gettimeout()
    if timeout is None or timeout <= 0:
        return None
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.c_size_t, ctypes.c_uint, ctypes.c_char_p, ctypes.c_size_t,
                       ctypes.c_int, ctypes.POINTER(ctypes.c_ulong)]
        fn.restype = ctypes.c_int
        fn._srb_signature_ready = True
    error = ctypes.c_ulong()
    status = fn(sock.fileno(), min(0xffffffff, round(timeout * 1000)), request, len(request),
                shoutcast, ctypes.byref(error))
    if error.value:
        raise ctypes.WinError(error.value)
    return status


_EncodedObserver = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)


@contextmanager
def vst_pipe_exchange(process):
    fn = getattr(_lib, "srb_vst_pipe_exchange", None)
    if sys.platform != "win32" or fn is None:
        yield None
        return
    import _winapi
    import msvcrt

    current = _winapi.GetCurrentProcess()

    def duplicate(pipe):
        return _winapi.DuplicateHandle(current, msvcrt.get_osfhandle(pipe.fileno()), current,
                                       0, False, _winapi.DUPLICATE_SAME_ACCESS)

    reader = duplicate(process.stdout)
    try:
        writer = duplicate(process.stdin)
        try:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, _FLOAT_PTR, _FLOAT_PTR, ctypes.c_size_t]
                fn.restype = ctypes.c_int
                fn._srb_signature_ready = True

            def exchange(block):
                output = np.empty_like(block)
                result = fn(reader, writer, block.ctypes.data_as(_FLOAT_PTR),
                            output.ctypes.data_as(_FLOAT_PTR), len(block))
                if result == 0:
                    raise EOFError("Puente desconectado")
                if result < 0:
                    raise ValueError("Respuesta VST inválida" if result == -1 else "Audio VST inválido")
                return output

            yield exchange
        finally:
            _winapi.CloseHandle(writer)
    finally:
        _winapi.CloseHandle(reader)


def send_encoded_stream(pipe, sock, observe):
    """Run the Windows pipe-to-socket loop with handles owned by this sender."""
    fn = getattr(_lib, "srb_encoded_send", None)
    if sys.platform != "win32" or fn is None:
        return False
    import _winapi
    import msvcrt

    with sock.dup() as output:
        timeout = output.gettimeout()
        if timeout is None or timeout <= 0:
            return False
        output.setblocking(False)
        process = _winapi.GetCurrentProcess()
        handle = _winapi.DuplicateHandle(
            process, msvcrt.get_osfhandle(pipe.fileno()), process,
            0, False, _winapi.DUPLICATE_SAME_ACCESS,
        )
        try:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint,
                               _EncodedObserver, ctypes.POINTER(ctypes.c_ulong)]
                fn.restype = ctypes.c_int
                fn._srb_signature_ready = True
            callback_error = None

            @_EncodedObserver
            def deliver(address, size):
                nonlocal callback_error
                try:
                    return bool(observe(address, size))
                except BaseException as exc:
                    callback_error = exc
                    return False

            error = ctypes.c_ulong()
            result = fn(handle, output.fileno(), min(0xffffffff, round(timeout * 1000)),
                        deliver, ctypes.byref(error))
            if callback_error is not None:
                raise callback_error
            if error.value:
                raise ctypes.WinError(error.value)
            if result != 0:
                raise EOFError("El codificador dejó de producir audio")
            return True
        finally:
            _winapi.CloseHandle(handle)


_RemoteReceive = ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)


class NativeRemotePacketReader:
    """Read bounded frames through an already authenticated TLS stream."""

    @classmethod
    def open(cls, connection):
        fn = getattr(_lib, "srb_remote_read_packet", None)
        if sys.platform != "win32" or fn is None or not hasattr(connection, "recv_into"):
            return None
        return cls(fn, connection.recv_into)

    def __init__(self, fn, receive):
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, _RemoteReceive, ctypes.c_void_p]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        self._read = fn
        self._payload = ctypes.create_string_buffer(4000)
        errors = self._errors = []

        @_RemoteReceive
        def read_into(_, address, size):
            try:
                view = memoryview((ctypes.c_ubyte * size).from_address(address)).cast("B")
                count = receive(view)
                if not 0 <= count <= size:
                    raise ValueError("Lectura de audio remoto inválida")
                return count
            except BaseException as exc:
                errors.append(exc)
                return 0

        self._receive = read_into

    def read(self):
        size = self._read(None, self._receive, self._payload)
        if self._errors:
            raise self._errors.pop()
        if size < 0:
            raise ValueError("Tamaño de paquete inválido")
        if not size:
            raise EOFError("Conexión cerrada")
        return ctypes.string_at(self._payload, size)


class NativeDistributionFrames:
    """Framing for distribution control/audio on an existing TLS connection."""

    @classmethod
    def open(cls, connection):
        if sys.platform != "win32" or _lib is None or not hasattr(connection, "recv_into"):
            return None
        try:
            return cls(_lib, connection.recv_into)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib, receive):
        self._pack = lib.srb_tunnel_pack
        self._read = lib.srb_tunnel_read
        p, z = ctypes.c_void_p, ctypes.c_size_t
        char = ctypes.c_char_p
        if not getattr(self._pack, "_srb_signature_ready", False):
            self._pack.argtypes = [p, ctypes.c_uint, char, z, char, z]
            self._pack.restype = z
            self._pack._srb_signature_ready = True
        if not getattr(self._read, "_srb_signature_ready", False):
            self._read.argtypes = [_RemoteReceive, p, ctypes.POINTER(z), ctypes.POINTER(z)]
            self._read.restype = ctypes.c_int
            self._read._srb_signature_ready = True
        self._payload = ctypes.create_string_buffer(262144)
        errors = self._errors = []

        @_RemoteReceive
        def read_into(_, address, size):
            try:
                view = memoryview((ctypes.c_ubyte * size).from_address(address)).cast("B")
                count = receive(view)
                if not 0 <= count <= size:
                    raise ValueError("Invalid distribution read")
                return count
            except BaseException as exc:
                errors.append(exc)
                return 0

        self._receive = read_into

    def pack(self, kind, name, payload):
        size = len(payload) + (len(name) + 2 if name else 0)
        if size > 262144:
            raise ValueError("Invalid tunnel frame size")
        out = ctypes.create_string_buffer(size + 5)
        count = self._pack(out, kind, name, len(name), payload, len(payload))
        if not count:
            raise ValueError("Invalid tunnel frame size")
        return memoryview(out).cast("B")[:count]

    def read(self):
        size, name = ctypes.c_size_t(), ctypes.c_size_t()
        kind = self._read(self._receive, self._payload, ctypes.byref(size), ctypes.byref(name))
        if self._errors:
            raise self._errors.pop()
        if kind == 0:
            raise EOFError("Distribution tunnel closed")
        if kind < 0:
            raise ValueError({
                -1: "Unknown tunnel frame", -2: "Invalid tunnel frame size",
                -3: "Invalid audio frame", -4: "Invalid mount length",
            }[kind])
        address = ctypes.addressof(self._payload)
        if kind == 1:
            return kind, ctypes.string_at(address, size.value)
        audio = address + 2 + name.value
        return kind, (ctypes.string_at(address + 2, name.value),
                      ctypes.string_at(audio, size.value - 2 - name.value))


class NativeRemotePacketHub:
    """Wire-frame audio once and fan it out to bounded subscriber queues."""

    @classmethod
    def open(cls):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib):
        self.lib = lib
        p, z, i = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        for name, args, restype in (
            ("create", [], p), ("destroy", [p], None),
            ("subscribe", [p, i], p), ("unsubscribe", [p, p], None),
            ("subscriber_destroy", [p], None),
            ("publish", [p, i, ctypes.c_char_p, z], i),
            ("take", [p, p, ctypes.c_uint], i),
        ):
            fn = getattr(lib, "srb_remote_hub_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_remote_hub_create()
        if not self.handle:
            raise MemoryError("Native remote packet hub")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_remote_hub_destroy(handle)

    def subscribe(self, bitrate):
        return _NativeRemoteSubscription(self, bitrate)

    def publish(self, bitrate, packet):
        result = self.lib.srb_remote_hub_publish(self.handle, bitrate, packet, len(packet))
        if result < 0:
            raise ValueError("Tamaño de paquete inválido")
        if result == 0:
            raise MemoryError("Cola de paquetes remotos")


class _NativeRemoteSubscription:
    def __init__(self, hub, bitrate):
        self.hub = hub
        self.buffer = ctypes.create_string_buffer(4002)
        self.handle = hub.lib.srb_remote_hub_subscribe(hub.handle, bitrate)
        if not self.handle:
            raise MemoryError("Native remote subscription")

    def __del__(self):
        if getattr(self, "handle", None):
            self.close()
            self.hub.lib.srb_remote_hub_subscriber_destroy(self.handle)

    def close(self):
        self.hub.lib.srb_remote_hub_unsubscribe(self.hub.handle, self.handle)

    def send_next(self, connection, timeout_ms):
        size = self.hub.lib.srb_remote_hub_take(self.handle, self.buffer, timeout_ms)
        if size < 0:
            return False
        if size:
            connection.sendall(memoryview(self.buffer).cast("B")[:size])
        return True


class NativeAudienceHub:
    """Share raw encoded audio and maintain independent listener queues."""

    @classmethod
    def open(cls, history):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib, history)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib, history):
        self.lib = lib
        p, z, i = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        for name, args, restype in (
            ("create", [z], p), ("destroy", [p], None),
            ("subscribe", [p, z, i], p), ("unsubscribe", [p, p], None),
            ("listener_destroy", [p], None), ("listener_closed", [p], i),
            ("publish", [p, ctypes.c_char_p, z], i),
            ("take", [p, ctypes.POINTER(p), ctypes.POINTER(z), ctypes.c_uint], i),
        ):
            fn = getattr(lib, "srb_audience_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_audience_create(history)
        if not self.handle:
            raise MemoryError("Native audience hub")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_audience_destroy(handle)

    def subscribe(self, capacity, disconnect_on_overflow=False):
        return _NativeAudienceQueue(self, capacity, disconnect_on_overflow)

    def publish(self, data):
        if not self.lib.srb_audience_publish(self.handle, data, len(data)):
            raise MemoryError("Native audience packet")


class _NativeAudienceQueue:
    def __init__(self, hub, capacity, disconnect):
        self.hub = hub
        self.handle = hub.lib.srb_audience_subscribe(hub.handle, capacity, disconnect)
        if not self.handle:
            raise MemoryError("Native audience listener")

    def __del__(self):
        if getattr(self, "handle", None):
            self.close()
            self.hub.lib.srb_audience_listener_destroy(self.handle)

    def close(self):
        self.hub.lib.srb_audience_unsubscribe(self.hub.handle, self.handle)

    def is_closed(self):
        return bool(self.hub.lib.srb_audience_listener_closed(self.handle))

    def get(self, timeout=1):
        address, size = ctypes.c_void_p(), ctypes.c_size_t()
        result = self.hub.lib.srb_audience_take(
            self.handle, ctypes.byref(address), ctypes.byref(size),
            max(0, min(0xffffffff, round(timeout * 1000))),
        )
        if result <= 0:
            raise queue.Empty
        return ctypes.string_at(address, size.value)


_AudienceRead = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
_AudiencePublish = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)


def pump_audience_source(connection, active, publish):
    """Pump an authenticated source through its existing socket."""

    fn = getattr(_lib, "srb_audience_source_pump", None)
    if sys.platform != "win32" or fn is None or not hasattr(connection, "recv_into"):
        return False
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [_AudienceRead, _AudiencePublish]
        fn.restype = ctypes.c_int
        fn._srb_signature_ready = True
    failure = None

    @_AudienceRead
    def receive(address, size):
        nonlocal failure
        try:
            if not active():
                return 0
            view = memoryview((ctypes.c_ubyte * size).from_address(address)).cast("B")
            return connection.recv_into(view)
        except TimeoutError:
            return -2
        except BaseException as exc:
            failure = exc
            return -1

    @_AudiencePublish
    def dispatch(address, size):
        nonlocal failure
        try:
            return active() and publish(ctypes.string_at(address, size))
        except BaseException as exc:
            failure = exc
            return 0

    result = fn(receive, dispatch)
    if failure is not None:
        raise failure
    if result < 0:
        raise OSError("Lectura inválida de la fuente de audio")
    return True


_IcySend = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
_IcyTitle = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_size_t))


class NativeIcyStream:
    @classmethod
    def open(cls, interval):
        if not interval or _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib, interval)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib, interval):
        self.lib = lib
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, restype in (
            ("create", [z], p), ("destroy", [p], None),
            ("send", [p, ctypes.c_char_p, z, _IcySend, _IcyTitle], ctypes.c_int),
        ):
            fn = getattr(lib, "srb_icy_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_icy_create(interval)
        if not self.handle:
            raise MemoryError("Native ICY stream")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_icy_destroy(handle)

    def send(self, chunk, sendall, get_title):
        current_title = None
        failure = None

        @_IcySend
        def send(address, size):
            nonlocal failure
            try:
                view = memoryview((ctypes.c_ubyte * size).from_address(address)).cast("B")
                sendall(view)
                return 1
            except BaseException as exc:
                failure = exc
                return 0

        @_IcyTitle
        def title(address, size):
            nonlocal current_title, failure
            try:
                current_title = get_title().encode("utf-8")
                address[0] = ctypes.cast(ctypes.c_char_p(current_title), ctypes.c_void_p)
                size[0] = len(current_title)
                return 1
            except BaseException as exc:
                failure = exc
                return 0

        result = self.lib.srb_icy_send(self.handle, chunk, len(chunk), send, title)
        if failure is not None:
            raise failure
        if result != 1:
            raise OSError("No se pudo enviar audio con metadatos ICY")


class NativeEncoderQueue:
    """Single-consumer PCM queue that drops the oldest pending block on overflow."""

    def __init__(self, capacity):
        if _lib is None or capacity <= 0:
            raise RuntimeError("Native encoder queue unavailable")
        self.lib = _lib
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, result in (
            ("create", [z], p), ("destroy", [p], None), ("close", [p], None),
            ("push", [p, ctypes.c_char_p, z], ctypes.c_int),
            ("take", [p, ctypes.POINTER(p), ctypes.POINTER(z), ctypes.c_uint], ctypes.c_int),
        ):
            fn = getattr(self.lib, "srb_encoder_queue_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        self.handle = self.lib.srb_encoder_queue_create(capacity)
        if not self.handle:
            raise MemoryError("Native encoder queue")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_encoder_queue_destroy(handle)

    def close(self):
        self.lib.srb_encoder_queue_close(self.handle)

    def push(self, pcm):
        if self.lib.srb_encoder_queue_push(self.handle, pcm, len(pcm)) < 0:
            raise MemoryError("Native encoder queue append")

    def push_monitor(self, address, size):
        fn = self.lib.srb_encoder_queue_try_push
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        result = fn(self.handle, address, size)
        if result == -2:
            raise queue.Full
        if result == -1:
            raise MemoryError("Native encoder monitor queue append")

    def feed_pipe(self, stream):
        """Run the Windows PCM writer with a handle owned by this feeder."""
        fn = getattr(self.lib, "srb_encoder_queue_feed", None)
        if sys.platform != "win32" or fn is None:
            return False
        import _winapi
        import msvcrt

        process = _winapi.GetCurrentProcess()
        handle = _winapi.DuplicateHandle(
            process, msvcrt.get_osfhandle(stream.fileno()), process,
            0, False, _winapi.DUPLICATE_SAME_ACCESS,
        )
        try:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                fn.restype = ctypes.c_ulong
                fn._srb_signature_ready = True
            error = fn(self.handle, handle)
            if error:
                raise ctypes.WinError(error)
            return True
        finally:
            _winapi.CloseHandle(handle)

    def get(self, timeout):
        """Return a borrowed PCM view valid until the consumer's next get."""
        address, size = ctypes.c_void_p(), ctypes.c_size_t()
        result = self.lib.srb_encoder_queue_take(
            self.handle, ctypes.byref(address), ctypes.byref(size),
            max(0, min(0xffffffff, round(timeout * 1000))),
        )
        if result == 0:
            raise queue.Empty
        if result < 0:
            return None
        block = (ctypes.c_ubyte * size.value).from_address(address.value)
        block._queue_owner = self
        return memoryview(block).cast("B")


class NativeRelayBuffer:
    """Fixed stereo PCM blocks with native producer backpressure and timed reads."""

    def __init__(self, frames, capacity):
        if _lib is None or frames <= 0 or capacity <= 0:
            raise RuntimeError("Native relay buffer unavailable")
        self.lib = _lib
        self.frames = frames
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, result in (
            ("create", [z, z], p), ("destroy", [p], None), ("close", [p], None),
            ("empty", [p], ctypes.c_int),
            ("put", [p, _FLOAT_PTR, ctypes.c_uint], ctypes.c_int),
            ("get", [p, _FLOAT_PTR, ctypes.c_uint], ctypes.c_int),
        ):
            fn = getattr(self.lib, "srb_relay_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        self.handle = self.lib.srb_relay_create(frames, capacity)
        if not self.handle:
            raise MemoryError("Native relay buffer")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_relay_destroy(handle)

    def close(self):
        self.lib.srb_relay_close(self.handle)

    def empty(self):
        return bool(self.lib.srb_relay_empty(self.handle))

    def put(self, block, timeout):
        block = np.require(block, dtype=np.float32, requirements=["C", "A"])
        if block.shape != (self.frames, 2):
            raise ValueError("Invalid relay PCM block")
        result = self.lib.srb_relay_put(self.handle, block.ctypes.data_as(_FLOAT_PTR),
                                       max(0, min(0xffffffff, round(timeout * 1000))))
        if result == 0:
            raise queue.Full
        if result < 0:
            raise EOFError

    def feed_pipe(self, stream):
        fn = getattr(self.lib, "srb_relay_feed", None)
        if sys.platform != "win32" or fn is None:
            return False
        import _winapi
        import msvcrt

        process = _winapi.GetCurrentProcess()
        handle = _winapi.DuplicateHandle(
            process, msvcrt.get_osfhandle(stream.fileno()), process,
            0, False, _winapi.DUPLICATE_SAME_ACCESS,
        )
        try:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                fn.restype = ctypes.c_ulong
                fn._srb_signature_ready = True
            error = fn(self.handle, handle)
            if error:
                raise ctypes.WinError(error)
            return True
        finally:
            _winapi.CloseHandle(handle)

    def get(self, timeout):
        block = np.empty((self.frames, 2), dtype=np.float32)
        result = self.lib.srb_relay_get(self.handle, block.ctypes.data_as(_FLOAT_PTR),
                                       max(0, min(0xffffffff, round(timeout * 1000))))
        if result <= 0:
            raise queue.Empty
        return block


class NativeBlockingOutput:
    """Write a stereo deck block to a blocking PortAudio stream."""

    @classmethod
    def open(cls, sd, stream, channels):
        fn = getattr(_lib, "srb_portaudio_write_stereo", None)
        if sys.platform != "win32" or fn is None or channels not in (1, 2):
            return None
        try:
            address = int(sd._ffi.cast("uintptr_t", sd._lib.Pa_WriteStream))
            handle = int(sd._ffi.cast("uintptr_t", stream._ptr))
            underflow = sd._lib.paOutputUnderflowed
            check = sd._check
        except (AttributeError, TypeError, ValueError):
            return None
        if not address or not handle:
            return None
        return cls(fn, stream, address, handle, channels, underflow, check)

    def __init__(self, fn, stream, address, handle, channels, underflow, check):
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, _FLOAT_PTR, ctypes.c_ulong, _FLOAT_PTR]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        self._write = fn
        self._stream = stream
        self._address = address
        self._handle = handle
        self._channels = channels
        self._underflow = underflow
        self._check = check
        self._mono = np.empty(1024, dtype=np.float32) if channels == 1 else None

    def write(self, stereo):
        stereo = np.require(stereo, dtype=np.float32, requirements=["C", "A"])
        if stereo.ndim != 2 or stereo.shape[1] != 2:
            raise ValueError("Expected stereo deck audio")
        if self._mono is not None and len(self._mono) < len(stereo):
            self._mono = np.empty(len(stereo), dtype=np.float32)
        mono = None if self._mono is None else self._mono.ctypes.data_as(_FLOAT_PTR)
        result = self._write(self._address, self._handle, stereo.ctypes.data_as(_FLOAT_PTR),
                             len(stereo), mono)
        if result == self._underflow:
            return True
        self._check(result)
        return False


def _open_portaudio_stream(sd, owner, kind, callback, options):
    """Use sounddevice's library-author API to give PortAudio a C callback."""
    stream_class = getattr(sd, "_StreamBase", None)
    ffi = getattr(sd, "_ffi", None)
    if stream_class is None or ffi is None or callback is None:
        return None
    address = ctypes.cast(callback, ctypes.c_void_p).value
    stream = stream_class(kind=kind, callback=ffi.cast("PaStreamCallback*", address),
                          userdata=ffi.cast("void*", owner.handle), **options)
    # Keep userdata valid for the lifetime of the PortAudio stream.
    stream._srb_callback_owner = owner
    return stream


class NativePlaybackQueue:
    """Bounded PortAudio FIFO with a partially consumed head kept in C++."""

    def __init__(self, capacity):
        if _lib is None or capacity < 1:
            raise RuntimeError("Native playback unavailable")
        self.lib = _lib
        p, z = ctypes.c_void_p, ctypes.c_size_t
        size_ptr = ctypes.POINTER(z)
        for name, args, result in (
            ("create", [z], p), ("destroy", [p], None),
            ("push", [p, _FLOAT_PTR, z], ctypes.c_int),
            ("render", [p, _FLOAT_PTR, z], z),
            ("take_stats", [p, size_ptr, size_ptr], None),
        ):
            fn = getattr(self.lib, "srb_portaudio_output_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        self.handle = self.lib.srb_portaudio_output_create(capacity)
        if not self.handle:
            raise MemoryError("Native playback")
        self._underflow = z()
        self._driver = z()

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_portaudio_output_destroy(handle)
            self.handle = None

    def put_nowait(self, block):
        block = np.require(block, dtype=np.float32, requirements=["C", "A"])
        if block.ndim != 2 or block.shape[1] != 2:
            raise ValueError("Expected stereo playback audio")
        if len(block) and not self.lib.srb_portaudio_output_push(
                self.handle, block.ctypes.data_as(_FLOAT_PTR), len(block)):
            raise queue.Full

    def render(self, out):
        if (out.ndim != 2 or out.shape[1] != 2 or out.dtype != np.float32
                or not out.flags.c_contiguous or not out.flags.aligned or not out.flags.writeable):
            raise ValueError("Expected a writable contiguous float32 stereo output buffer")
        return self.lib.srb_portaudio_output_render(self.handle, out.ctypes.data_as(_FLOAT_PTR), len(out))

    def open_portaudio_stream(self, sd, **options):
        callback = getattr(self.lib, "srb_portaudio_output_callback", None)
        return _open_portaudio_stream(sd, self, "output", callback, options)

    def update_stats(self, stats):
        self.lib.srb_portaudio_output_take_stats(
            self.handle, ctypes.byref(self._underflow), ctypes.byref(self._driver))
        stats["underflow"] += self._underflow.value
        stats["driver"] += self._driver.value


def transition_envelope(frames, elapsed, duration, rate, entering):
    if _lib is None or not hasattr(_lib, "srb_transition"):
        return None
    if frames == 0:
        return np.empty((0, 1), dtype=np.float32)
    out = np.empty((frames, 1), dtype=np.float32)
    ptr = _FLOAT_PTR
    fn = _lib.srb_transition
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_int]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), frames, elapsed, duration, rate, int(entering))
    return out

def duck_envelope(frames, a, b, c, d):
    if _lib is None or not hasattr(_lib, "srb_duck_envelope"):
        return None
    if frames == 0:
        return np.empty((0, 1), dtype=np.float32)
    out = np.empty((frames, 1), dtype=np.float32)
    ptr = _FLOAT_PTR
    fn = _lib.srb_duck_envelope
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t] + [ctypes.c_double]*4
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), frames, a, b, c, d)
    return out

def voice_rms(block):
    if not block.size:
        return 0.0
    if block.ndim == 2 and block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_channel_power_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t, ctypes.c_size_t]
                fn64.restype = ctypes.c_double
                fn64._srb_signature_ready = True
            power = fn64(block.ctypes.data_as(_DOUBLE_PTR), *block.shape)
            return power ** 0.5
    if (_lib is not None and hasattr(_lib, "srb_voice_rms")
            and block.ndim == 2 and block.shape[1] == 2 and len(block)
            and block.dtype == np.float32 and block.flags.c_contiguous
            and block.flags.aligned):
        ptr = _FLOAT_PTR
        fn = _lib.srb_voice_rms
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t]
            fn.restype = ctypes.c_float
            fn._srb_signature_ready = True
        return float(fn(block.ctypes.data_as(ptr), len(block)))
    return float(np.sqrt(np.max(np.mean(block * block, axis=0))))

class TonePowerBank:
    def __init__(self, bank):
        self.bank = bank
        self.real = np.require(bank.real, dtype=np.float64, requirements=["C", "A"])
        self.imag = np.require(bank.imag, dtype=np.float64, requirements=["C", "A"])
        self.fn = getattr(_lib, "srb_tone_power", None)
        if self.fn is not None and not getattr(self.fn, "_srb_signature_ready", False):
            ptr = _DOUBLE_PTR
            self.fn.argtypes = [ptr, ptr, ptr, ptr, ctypes.c_size_t, ctypes.c_size_t]
            self.fn.restype = None
            self.fn._srb_signature_ready = True

    def power(self, samples):
        if (isinstance(samples, np.ndarray) and samples.dtype == np.float32
                and samples.shape == (self.real.shape[1],)
                and samples.flags.c_contiguous and samples.flags.aligned):
            fn32 = getattr(_lib, "srb_tone_power_f32", None)
            if fn32 is not None:
                ptr = _DOUBLE_PTR
                if not getattr(fn32, "_srb_signature_ready", False):
                    fn32.argtypes = [ptr, _FLOAT_PTR, ptr, ptr, ctypes.c_size_t, ctypes.c_size_t]
                    fn32.restype = None
                    fn32._srb_signature_ready = True
                out = np.empty(self.real.shape[0], dtype=np.float64)
                fn32(out.ctypes.data_as(ptr), samples.ctypes.data_as(_FLOAT_PTR),
                     self.real.ctypes.data_as(ptr), self.imag.ctypes.data_as(ptr),
                     len(samples), len(out))
                return out
        if self.fn is None:
            return abs(self.bank @ samples)**2
        samples = np.require(samples, dtype=np.float64, requirements=["C", "A"])
        if samples.shape != (self.real.shape[1],):
            return abs(self.bank @ samples)**2
        out = np.empty(self.real.shape[0], dtype=np.float64)
        ptr = _DOUBLE_PTR
        self.fn(out.ctypes.data_as(ptr), samples.ctypes.data_as(ptr),
                self.real.ctypes.data_as(ptr), self.imag.ctypes.data_as(ptr),
                len(samples), len(out))
        return out

def pcm16le(data):
    if isinstance(data, np.ndarray) and data.dtype == np.float64 and data.flags.c_contiguous and data.flags.aligned:
        fn64 = getattr(_lib, "srb_pcm16le_f64", None)
        if fn64 is not None:
            if not data.size:
                return b""
            out = np.empty(data.size * 2, dtype=np.uint8)
            byteptr = ctypes.POINTER(ctypes.c_ubyte)
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [byteptr, _DOUBLE_PTR, ctypes.c_size_t]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(out.ctypes.data_as(byteptr), data.ctypes.data_as(_DOUBLE_PTR), data.size)
            return out.tobytes()
    fn = getattr(_lib, "srb_pcm16le", None)
    if fn is None:
        return None
    data = np.require(data, dtype=np.float32, requirements=["C", "A"])
    if not data.size:
        return b""
    out = np.empty(data.size * 2, dtype=np.uint8)
    ptr = _FLOAT_PTR
    byteptr = ctypes.POINTER(ctypes.c_ubyte)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [byteptr, ptr, ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(byteptr), data.ctypes.data_as(ptr), data.size)
    return out.tobytes()

def encode_broadcast_pcm16le(data, divisor):
    """Prepare interleaved stereo PCM using the encoder's truncating quantizer."""
    if (data.dtype == np.float64 and data.ndim in (1, 2) and data.size
            and data.flags.c_contiguous and data.flags.aligned):
        fn64 = getattr(_lib, "srb_encoder_pcm16le_f64", None)
        if fn64 is not None:
            channels = 1 if data.ndim == 1 else data.shape[1]
            out = np.empty(len(data) * 4, dtype=np.uint8)
            byteptr = ctypes.POINTER(ctypes.c_ubyte)
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [byteptr, _DOUBLE_PTR, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_float]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(out.ctypes.data_as(byteptr), data.ctypes.data_as(_DOUBLE_PTR), len(data), channels, divisor)
            return out.tobytes()
    fn = getattr(_lib, "srb_encoder_pcm16le", None)
    if fn is None or data.ndim not in (1, 2) or not data.size:
        return None
    data = np.require(data, dtype=np.float32, requirements=["C", "A"])
    channels = 1 if data.ndim == 1 else data.shape[1]
    out = np.empty(len(data) * 4, dtype=np.uint8)
    byteptr = ctypes.POINTER(ctypes.c_ubyte)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [byteptr, _FLOAT_PTR, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(byteptr), data.ctypes.data_as(_FLOAT_PTR), len(data), channels, divisor)
    return out.tobytes()


class _PeakState(ctypes.Structure):
    _fields_ = [("peak", ctypes.c_double), ("maximum", ctypes.c_double), ("clips", ctypes.c_size_t)]


def encoder_meter(levels, audio, *, decoded=False):
    name = "srb_encoder_decoded_meter" if decoded else "srb_encoder_meter"
    fn = getattr(_lib, name, None)
    _, _, maximum, clips = levels
    if decoded:
        if fn is None:
            peak = peak_level(np.frombuffer(audio, dtype="<f4", count=len(audio) // 4))
            return (peak, peak, max(maximum, peak), clips + int(peak >= 1.0)) if np.isfinite(peak) else None
        src, ptr = audio, ctypes.c_char_p
        size = len(src)
    else:
        if fn is None or audio.dtype != np.float32 or not audio.flags.c_contiguous or not audio.flags.aligned:
            peak = peak_level(audio)
            return peak, peak, max(maximum, peak), clips + int(peak >= 1.0)
        src, ptr = audio.ctypes.data_as(_FLOAT_PTR), _FLOAT_PTR
        size = audio.size
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.POINTER(_PeakState), ptr, ctypes.c_size_t]
        fn.restype = ctypes.c_int if decoded else None
        fn._srb_signature_ready = True
    state = _PeakState(0.0, maximum, clips)
    valid = fn(ctypes.byref(state), src, size)
    if decoded and not valid:
        return None
    return state.peak, state.peak, state.maximum, state.clips


def vst_output(audio, gain, protect, ceiling):
    fn = getattr(_lib, "srb_vst_output", None)
    if fn is None or audio.dtype != np.float32 or not audio.flags.c_contiguous or not audio.flags.aligned:
        output = audio * gain
        peak = peak_level(output)
        if protect and peak > ceiling:
            output = output * (ceiling / peak)
        return output, peak
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [_FLOAT_PTR, _FLOAT_PTR, ctypes.c_size_t, ctypes.c_float,
                       ctypes.c_int, ctypes.c_double]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    output = np.empty_like(audio)
    peak = fn(output.ctypes.data_as(_FLOAT_PTR), audio.ctypes.data_as(_FLOAT_PTR),
              audio.size, gain, protect, ceiling)
    return output, peak


def peak_level(block):
    if not block.size:
        return 0.0
    if block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_peak_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t]
                fn64.restype = ctypes.c_double
                fn64._srb_signature_ready = True
            return float(fn64(block.ctypes.data_as(_DOUBLE_PTR), block.size))
    fn = getattr(_lib, "srb_peak", None)
    if (fn is None or block.dtype != np.float32 or not block.flags.c_contiguous
            or not block.flags.aligned or not block.size):
        return float(np.max(np.abs(block)))
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t]
        fn.restype = ctypes.c_float
        fn._srb_signature_ready = True
    return float(fn(block.ctypes.data_as(ptr), block.size))

def clip_audio(block):
    if block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_clip_f64", None)
        if fn64 is not None:
            out = np.empty_like(block)
            if block.size:
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [_DOUBLE_PTR, _DOUBLE_PTR, ctypes.c_size_t]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(_DOUBLE_PTR), block.ctypes.data_as(_DOUBLE_PTR), block.size)
            return out
    fn = getattr(_lib, "srb_clip_float", None)
    if (fn is None or block.dtype != np.float32 or not block.flags.c_contiguous
            or not block.flags.aligned):
        return np.clip(block, -1, 1)
    out = np.empty_like(block)
    if not out.size:
        return out
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr), block.size)
    return out

def modulated_delay(joined, history, sr, phase, rate, depth, delay, width, mix):
    fn = getattr(_lib, "srb_modulated_delay", None)
    if (fn is None or history < 3 or len(joined) <= history or sr <= 0
            or not all(np.isfinite(v) for v in (sr, phase, rate, depth, delay, width, mix))):
        return None
    joined = np.require(joined, dtype=np.float32, requirements=["C", "A"])
    if joined.ndim != 2 or joined.shape[1] != 2:
        return None
    out = np.empty((len(joined)-history, 2), dtype=np.float32)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t] + [ctypes.c_double]*7
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), joined.ctypes.data_as(ptr), history, len(out),
       sr, phase, rate, depth, delay, width, mix)
    return out


def decode_pcm16le(data):
    """Decode PCM16LE to a flat float32 array, with NumPy fallback."""
    src = np.frombuffer(data, dtype=np.uint8)
    if not src.size:
        return np.empty(0, dtype=np.float32)
    if src.size % 2:
        raise ValueError("Incomplete PCM16 sample")
    fn = getattr(_lib, "srb_decode_pcm16le", None)
    if fn is None:
        return np.frombuffer(data, dtype="<i2").astype(np.float32) / np.float32(32768)
    out = np.empty(src.size // 2, dtype=np.float32)
    ptr = _FLOAT_PTR
    byteptr = ctypes.POINTER(ctypes.c_ubyte)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, byteptr, ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), src.ctypes.data_as(byteptr), out.size)
    return out


def encode_remote_pcm16le(block, channels):
    """Preserve remote PCM rounding and mono downmix semantics."""
    if channels not in (1, 2):
        raise ValueError("Invalid PCM channel count")
    block = np.require(block, dtype=np.float32, requirements=["C", "A"])
    if block.ndim != 2 or block.shape[1] != 2:
        raise ValueError("Expected stereo audio")
    if not len(block):
        return b""
    fn = getattr(_lib, "srb_encode_remote_pcm16le", None)
    if fn is None:
        pcm = block.mean(axis=1, keepdims=True) if channels == 1 else block
        pcm = np.clip(np.nan_to_num(pcm), -1, 1)
        return np.rint(pcm * 32767).astype("<i2").tobytes()
    out = np.empty(len(block)*channels*2, dtype=np.uint8)
    ptr = _FLOAT_PTR
    byteptr = ctypes.POINTER(ctypes.c_ubyte)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [byteptr, ptr, ctypes.c_size_t, ctypes.c_int]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(byteptr), block.ctypes.data_as(ptr), len(block), channels)
    return out.tobytes()


def decode_remote_pcm16le(data, channels):
    """Decode interleaved PCM directly to the stereo receiver layout."""
    if channels not in (1, 2):
        raise ValueError("Invalid PCM channel count")
    src = np.frombuffer(data, dtype=np.uint8)
    if not src.size:
        return np.empty((0, 2), dtype=np.float32)
    if src.size % (2*channels):
        raise ValueError("Incomplete PCM frame")
    fn = getattr(_lib, "srb_decode_remote_pcm16le", None)
    if fn is None:
        pcm = decode_pcm16le(data).reshape(-1, channels)
        return np.repeat(pcm, 2, axis=1) if channels == 1 else pcm
    out = np.empty((src.size//(2*channels), 2), dtype=np.float32)
    ptr = _FLOAT_PTR
    byteptr = ctypes.POINTER(ctypes.c_ubyte)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, byteptr, ctypes.c_size_t, ctypes.c_int]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), src.ctypes.data_as(byteptr), len(out), channels)
    return out


def gain_clip_inplace(block, gain):
    """Apply output gain and clipping without allocating a temporary block."""
    if (block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned
            and block.flags.writeable and isinstance(gain, (float, np.float64))):
        fn64 = getattr(_lib, "srb_gain_clip_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t, ctypes.c_double]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(block.ctypes.data_as(_DOUBLE_PTR), block.size, gain)
            return block
    fn = getattr(_lib, "srb_gain_clip_float", None)
    if (fn is None or block.dtype != np.float32 or not block.flags.c_contiguous
            or not block.flags.aligned or not block.flags.writeable):
        if gain != 1.0:
            np.multiply(block, gain, out=block)
        np.clip(block, -1, 1, out=block)
        return block
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    data = block.ctypes.data_as(ptr)
    fn(data, data, block.size, gain)
    return block


def remote_gain_ramp(block, start, step):
    if (block.ndim == 2 and len(block) and block.dtype == np.float64
            and block.flags.c_contiguous and block.flags.aligned
            and np.isfinite(start) and np.isfinite(step)):
        fn64 = getattr(_lib, "srb_remote_gain_ramp_f64", None)
        if fn64 is not None:
            out = np.empty_like(block)
            ptr = _DOUBLE_PTR
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, ctypes.c_double]
                fn64.restype = ctypes.c_float
                fn64._srb_signature_ready = True
            last = fn64(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr),
                        len(block), block.shape[1], start, step)
            return out, float(last)
    fn = getattr(_lib, "srb_remote_gain_ramp", None)
    if (fn is None or block.ndim != 2 or not len(block) or block.dtype != np.float32
            or not block.flags.c_contiguous or not block.flags.aligned
            or not np.isfinite(start) or not np.isfinite(step)):
        gains = np.clip(start + step * np.arange(1, len(block)+1), 0, 1).astype(np.float32)
        return block * gains[:, None], float(gains[-1]) if len(gains) else start
    out = np.empty_like(block)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, ctypes.c_double]
        fn.restype = ctypes.c_float
        fn._srb_signature_ready = True
    last = fn(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr), len(block), block.shape[1], start, step)
    return out, float(last)


def relay_silence(block, threshold, limit, silent, quiet_frames):
    if (block.dtype == np.float64 and block.ndim == 2 and block.flags.c_contiguous
            and block.flags.aligned and quiet_frames >= 0):
        fn64 = getattr(_lib, "srb_relay_silence_f64", None)
        if fn64 is not None:
            z, d = ctypes.c_size_t, ctypes.c_double
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, z, z, d, d, ctypes.c_int, ctypes.POINTER(z)]
                fn64.restype = ctypes.c_int
                fn64._srb_signature_ready = True
            quiet = z(quiet_frames)
            state = fn64(block.ctypes.data_as(_DOUBLE_PTR), len(block), block.shape[1],
                         threshold, limit, silent, ctypes.byref(quiet))
            return bool(state), quiet.value
    fn = getattr(_lib, "srb_relay_silence", None)
    if (fn is not None and block.dtype == np.float32 and block.ndim == 2 and block.shape[1] == 2
            and block.flags.c_contiguous and block.flags.aligned):
        z, d = ctypes.c_size_t, ctypes.c_double
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [_FLOAT_PTR, z, d, d, ctypes.c_int, ctypes.POINTER(z)]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        quiet = z(quiet_frames)
        state = fn(block.ctypes.data_as(_FLOAT_PTR), len(block), threshold, limit,
                   silent, ctypes.byref(quiet))
        return bool(state), quiet.value
    power = max_channel_power(block)
    if not silent:
        quiet_frames = quiet_frames + len(block) if power < threshold else 0
        return quiet_frames >= limit, quiet_frames
    return (False, 0) if power >= threshold else (True, quiet_frames)


def relay_clock(tick, now, frames, mode):
    fn = getattr(_lib, "srb_relay_clock", None)
    if fn is None:
        if mode == 0:
            tick = max(tick, now - .1)
        tick += frames / 44100
        return now if mode == 1 and tick < now - .2 else tick
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.c_double, ctypes.c_double, ctypes.c_size_t, ctypes.c_int]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    return fn(tick, now, frames, mode)


class RelayPacer:
    """Maintain the relay deadline and interrupt native waits on shutdown."""

    def __init__(self, stop_event):
        self._stop = stop_event
        self._tick = 0.0
        self.handle = None
        self.lib = _lib if sys.platform == "win32" else None
        if self.lib is not None:
            p = ctypes.c_void_p
            try:
                for name, args, restype in (
                    ("create", [], p), ("destroy", [p], None), ("stop", [p], None),
                    ("reset", [p], None), ("wait", [p, ctypes.c_size_t, ctypes.c_int], None),
                ):
                    fn = getattr(self.lib, "srb_relay_pacer_" + name)
                    if not getattr(fn, "_srb_signature_ready", False):
                        fn.argtypes, fn.restype = args, restype
                        fn._srb_signature_ready = True
                self.handle = self.lib.srb_relay_pacer_create()
            except AttributeError:
                pass

    def __del__(self):
        if self.handle:
            self.lib.srb_relay_pacer_destroy(self.handle)

    def stop(self):
        if self.handle:
            self.lib.srb_relay_pacer_stop(self.handle)

    def reset(self):
        if self.handle:
            self.lib.srb_relay_pacer_reset(self.handle)
        else:
            self._tick = time.monotonic()

    def wait(self, frames, mode):
        if self._stop.is_set():
            return
        if self.handle:
            self.lib.srb_relay_pacer_wait(self.handle, frames, mode)
        else:
            self._tick = relay_clock(self._tick, time.monotonic(), frames, mode)
            self._stop.wait(max(0, self._tick - time.monotonic()))


def remote_jitter_plan(available, target, block, primed):
    fn = getattr(_lib, "srb_remote_jitter_plan", None)
    if fn is None or block < 12:
        if not primed and available < target:
            return 0, 0
        count = block + max(-12, min(12, int((available - target) * .008)))
        return (-1 if available < count else 1), count
    z = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [z, z, z, ctypes.c_int, ctypes.POINTER(z)]
        fn.restype = ctypes.c_int
        fn._srb_signature_ready = True
    count = z()
    status = fn(available, target, block, primed, ctypes.byref(count))
    return status, count.value


class _DuckState(ctypes.Structure):
    _fields_ = [(name, ctypes.c_double) for name in ("manual_gain", "auto_gain", "voice_until")]


def duck_control(frames, rate, current, now, voice_enabled, voice, hold_ms,
                 manual_floor, manual_active, manual_times, auto_floor, auto_times):
    fn = getattr(_lib, "srb_duck_control", None)
    if fn is None or rate <= 0:
        return None
    d, i = ctypes.c_double, ctypes.c_int
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [_FLOAT_PTR, ctypes.c_size_t, d, ctypes.POINTER(_DuckState), d,
                       i, i, d, d, i] + [d] * 5
        fn.restype = i
        fn._srb_signature_ready = True
    state = _DuckState(*current)
    envelope = np.empty((frames, 1), dtype=np.float32)
    varies = fn(envelope.ctypes.data_as(_FLOAT_PTR), frames, rate, ctypes.byref(state),
                now, voice_enabled, voice, hold_ms, manual_floor, manual_active,
                *manual_times, auto_floor, *auto_times)
    gain = envelope if varies else min(state.manual_gain, state.auto_gain)
    return gain, state.manual_gain, state.auto_gain, state.voice_until


def max_channel_power(block):
    if not block.size:
        return 0.0
    if block.ndim == 2 and block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_channel_power_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t, ctypes.c_size_t]
                fn64.restype = ctypes.c_double
                fn64._srb_signature_ready = True
            power = fn64(block.ctypes.data_as(_DOUBLE_PTR), *block.shape)
            return power
    fn = getattr(_lib, "srb_max_channel_power", None)
    if (fn is None or block.ndim != 2 or not block.size or block.dtype != np.float32
            or not block.flags.c_contiguous or not block.flags.aligned):
        return float(np.max(np.mean(block.astype(np.float64)**2, axis=0)))
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_size_t]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    return float(fn(block.ctypes.data_as(ptr), block.shape[0], block.shape[1]))


def audible_window(block, window, threshold, reverse=False):
    if not len(block):
        return None
    if (block.ndim == 2 and block.shape[1] and block.dtype == np.float64
            and block.flags.c_contiguous and block.flags.aligned
            and isinstance(window, (int, np.integer)) and window > 0):
        fn64 = getattr(_lib, "srb_audible_window_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, ctypes.c_int]
                fn64.restype = ctypes.c_int64
                fn64._srb_signature_ready = True
            hit = fn64(block.ctypes.data_as(_DOUBLE_PTR), len(block), block.shape[1],
                       window, threshold, int(reverse))
            return int(hit) if hit >= 0 else None
    fn = getattr(_lib, "srb_audible_window", None)
    if (fn is None or block.ndim != 2 or block.dtype != np.float32
            or not block.flags.c_contiguous or not block.flags.aligned):
        peaks = np.max(np.abs(block), axis=1)
        hits = np.flatnonzero(np.maximum.reduceat(peaks, np.arange(0, len(peaks), window)) >= threshold)
        return int(hits[-1] if reverse else hits[0]) if len(hits) else None
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_float, ctypes.c_int]
        fn.restype = ctypes.c_int64
        fn._srb_signature_ready = True
    hit = fn(block.ctypes.data_as(ptr), len(block), block.shape[1], window, threshold, int(reverse))
    return int(hit) if hit >= 0 else None


def resample_track_into(out, audio, scale):
    if (audio.ndim == 2 and out.ndim == 2 and len(audio)
            and audio.shape[1] == out.shape[1] and np.isfinite(scale) and scale >= 0
            and all(a.dtype == np.float64 and a.flags.c_contiguous and a.flags.aligned for a in (audio, out))
            and out.flags.writeable and not np.may_share_memory(audio, out)):
        fn64 = getattr(_lib, "srb_resample_track_f64", None)
        if fn64 is not None:
            ptr = _DOUBLE_PTR
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio), audio.shape[1], len(out), scale)
            return True
    fn = getattr(_lib, "srb_resample_track", None)
    if (fn is None or audio.ndim != 2 or out.ndim != 2 or not len(audio)
            or audio.shape[1] != out.shape[1] or not np.isfinite(scale) or scale < 0
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (audio, out))
            or not out.flags.writeable or np.may_share_memory(audio, out)):
        return False
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio), audio.shape[1], len(out), scale)
    return True


def _pyav_library(av, name):
    package = Path(av.__file__).resolve().parent
    directories = (package.parent / "av.libs", package / ".libs", package,
                   Path(getattr(sys, "_MEIPASS", package.parent)))
    for directory in directories:
        for path in sorted(directory.glob(f"{name}-*.dll")):
            try:
                return ctypes.CDLL(str(path))
            except OSError:
                continue
    return None


class NativeRemoteOpusEncoder:
    """Encode the remote protocol's 20 ms frames through PyAV's libopus."""

    @classmethod
    def open(cls, av, bitrate, channels):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            opus = _pyav_library(av, "libopus")
            return cls(_lib, opus, bitrate, channels) if opus is not None else None
        except (AttributeError, OSError, RuntimeError):
            return None

    def __init__(self, lib, opus, bitrate, channels):
        self.lib = lib
        self.opus = opus
        self.channels = channels
        p, i = ctypes.c_void_p, ctypes.c_int
        for name, args, restype in (
            ("create", [p] * 4 + [i, i], p), ("destroy", [p], None),
            ("encode", [p, _FLOAT_PTR, p, i], i),
        ):
            fn = getattr(lib, "srb_remote_opus_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_remote_opus_create(
            opus.opus_encoder_create, opus.opus_encoder_destroy, opus.opus_encoder_ctl,
            opus.opus_encode_float, channels, bitrate,
        )
        if not self.handle:
            raise RuntimeError("No se pudo inicializar el codificador Opus")
        self.packet = ctypes.create_string_buffer(4000)

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_remote_opus_destroy(handle)

    def encode(self, block):
        block = np.require(block, dtype=np.float32, requirements=["C", "A"])
        if block.shape != (960, self.channels):
            raise ValueError("Se requiere un bloque Opus de 20 ms a 48 kHz")
        size = self.lib.srb_remote_opus_encode(self.handle, block.ctypes.data_as(_FLOAT_PTR),
                                               self.packet, len(self.packet))
        if size < 0:
            raise RuntimeError(f"Error codificando audio Opus ({size})")
        return [ctypes.string_at(self.packet, size)] if size else []


class NativeRemoteOpusDecoder:
    """Decode raw Opus packets directly into interleaved float32 frames."""

    @classmethod
    def open(cls, av, channels):
        # libopus and FFmpeg can use different downmixes on intensity-stereo packets.
        if channels != 2 or _lib is None or sys.platform != "win32":
            return None
        try:
            opus = _pyav_library(av, "libopus")
            return cls(_lib, opus, channels) if opus is not None else None
        except (AttributeError, OSError, RuntimeError):
            return None

    def __init__(self, lib, opus, channels):
        self.lib = lib
        self.opus = opus
        self.channels = channels
        p, i = ctypes.c_void_p, ctypes.c_int
        for name, args, restype in (
            ("decoder_create", [p, p, p, i], p), ("decoder_destroy", [p], None),
            ("decode", [p, ctypes.c_char_p, i, _FLOAT_PTR, i], i),
        ):
            fn = getattr(lib, "srb_remote_opus_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_remote_opus_decoder_create(
            opus.opus_decoder_create, opus.opus_decoder_destroy, opus.opus_decode_float, channels,
        )
        if not self.handle:
            raise RuntimeError("No se pudo inicializar el decodificador Opus")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_remote_opus_decoder_destroy(handle)

    def decode(self, packet):
        if not packet or len(packet) > 4000:
            raise ValueError("Paquete Opus inválido")
        # A single Opus packet may represent up to 120 ms at 48 kHz.
        output = np.empty((5760, self.channels), dtype=np.float32)
        frames = self.lib.srb_remote_opus_decode(
            self.handle, bytes(packet), len(packet), output.ctypes.data_as(_FLOAT_PTR), len(output),
        )
        if frames < 0:
            raise ValueError(f"Paquete Opus inválido ({frames})")
        return [output[:frames]] if frames else []


class NativeRemoteResampler:
    """Process interleaved stereo directly through PyAV's libswresample."""

    @classmethod
    def open(cls, av, source_rate, target_rate):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            libraries = (_pyav_library(av, "swresample"), _pyav_library(av, "avutil"))
            if any(lib is None for lib in libraries):
                return None
            return cls(_lib, *libraries, source_rate, target_rate)
        except (AttributeError, OSError, RuntimeError):
            return None

    def __init__(self, lib, swr, avutil, source_rate, target_rate):
        self.lib = lib
        self.dependencies = swr, avutil
        p, i = ctypes.c_void_p, ctypes.c_int
        for name, args, restype in (
            ("create", [p] * 6 + [ctypes.c_char_p] * 2, p),
            ("destroy", [p], None), ("capacity", [p, i], i),
            ("convert", [p, _FLOAT_PTR, i, _FLOAT_PTR, i], i),
        ):
            fn = getattr(lib, "srb_remote_resampler_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_remote_resampler_create(
            swr.swr_alloc, swr.swr_free, swr.swr_init, avutil.av_opt_set,
            swr.swr_get_out_samples, swr.swr_convert,
            str(source_rate).encode("ascii"), str(target_rate).encode("ascii"),
        )
        if not self.handle:
            raise RuntimeError("No se pudo inicializar el remuestreador remoto")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_remote_resampler_destroy(handle)

    def convert(self, block):
        block = np.require(block, dtype=np.float32, requirements=["C", "A"]).reshape(-1, 2)
        if not len(block):
            return block
        if len(block) > 0x7fffffff:
            raise ValueError("Bloque remoto demasiado largo")
        capacity = self.lib.srb_remote_resampler_capacity(self.handle, len(block))
        if capacity < 0:
            raise RuntimeError(f"No se pudo dimensionar el remuestreo remoto ({capacity})")
        out = np.empty((capacity, 2), dtype=np.float32)
        frames = self.lib.srb_remote_resampler_convert(
            self.handle, out.ctypes.data_as(_FLOAT_PTR), capacity,
            block.ctypes.data_as(_FLOAT_PTR), len(block),
        )
        if frames < 0:
            raise RuntimeError(f"Error remuestreando audio remoto ({frames})")
        return out[:frames]


class NativeBusQueue:
    """Fixed-capacity destination queue with atomic oldest-block eviction."""

    @classmethod
    def open(cls, frames, capacity):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib, frames, capacity)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib, frames, capacity):
        self.lib, self.frames = lib, frames
        p, z, i = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        for name, args, restype in (
            ("create", [z, z], p), ("destroy", [p], None), ("close", [p], None),
            ("push", [p, _FLOAT_PTR], i), ("take", [p, _FLOAT_PTR, ctypes.c_uint], i),
        ):
            fn = getattr(lib, "srb_bus_queue_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_bus_queue_create(frames, capacity)
        if not self.handle:
            raise MemoryError("Native broadcast destination queue")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_bus_queue_destroy(handle)

    def push_latest(self, block):
        address = None
        if block is not None:
            block = np.require(block, dtype=np.float32, requirements=["C", "A"])
            if block.shape != (self.frames, 2):
                raise ValueError("Invalid broadcast destination PCM block")
            address = block.ctypes.data_as(_FLOAT_PTR)
        return self.lib.srb_bus_queue_push(self.handle, address)

    def get(self, timeout):
        block = np.empty((self.frames, 2), dtype=np.float32)
        result = self.lib.srb_bus_queue_take(
            self.handle, block.ctypes.data_as(_FLOAT_PTR),
            max(0, min(0xffffffff, round(timeout * 1000))),
        )
        if not result:
            raise queue.Empty
        return block if result == 1 else None

    def get_nowait(self):
        return self.get(timeout=0)

    def close(self):
        self.lib.srb_bus_queue_close(self.handle)


class BroadcastClock:
    """Pace master bus blocks and cap catch-up after a stall."""

    def __init__(self, interval, stop_event):
        self.handle = None
        self.lib = _lib if sys.platform == "win32" else None
        if self.lib is not None:
            p = ctypes.c_void_p
            try:
                for name, args, restype in (
                    ("create", [ctypes.c_double], p), ("destroy", [p], None),
                    ("stop", [p], None), ("next", [p], ctypes.c_int),
                ):
                    fn = getattr(self.lib, "srb_bus_clock_" + name)
                    if not getattr(fn, "_srb_signature_ready", False):
                        fn.argtypes, fn.restype = args, restype
                        fn._srb_signature_ready = True
                self.handle = self.lib.srb_bus_clock_create(interval)
            except AttributeError:
                pass
        self._stop = stop_event
        self._interval = interval
        self._next = time.perf_counter()

    def __del__(self):
        if self.handle:
            self.lib.srb_bus_clock_destroy(self.handle)

    def next(self):
        if self._stop.is_set():
            return False
        if self.handle:
            return bool(self.lib.srb_bus_clock_next(self.handle))
        if self._stop.wait(max(0, self._next - time.perf_counter())):
            return False
        self._next += self._interval
        now = time.perf_counter()
        if self._next < now - self._interval * 12:
            self._next = now - self._interval * 4
        return True

    def stop(self):
        self._stop.set()
        if self.handle:
            self.lib.srb_bus_clock_stop(self.handle)


class NativeRecordingQueue:
    """Bound the recording backlog and let the writer drain it after close."""

    @classmethod
    def open(cls):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib)
        except (AttributeError, MemoryError):
            return None

    def __init__(self, lib):
        self.lib = lib
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, restype in (
            ("create", [], p), ("destroy", [p], None), ("close", [p], None),
            ("push", [p, _FLOAT_PTR, z, z], None),
            ("read", [p, _FLOAT_PTR, z, ctypes.POINTER(z)], z),
            ("take_drops", [p], z),
        ):
            fn = getattr(lib, "srb_recording_queue_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.buffer = np.empty((8192, 2), dtype=np.float32)
        self.handle = lib.srb_recording_queue_create()
        if not self.handle:
            raise MemoryError("Native recording queue")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_recording_queue_destroy(handle)

    def push(self, stereo, limit):
        block = np.require(stereo, dtype=np.float32, requirements=["C", "A"])
        if block.ndim != 2 or block.shape[1] != 2:
            raise ValueError("Invalid recording PCM block")
        self.lib.srb_recording_queue_push(
            self.handle, block.ctypes.data_as(_FLOAT_PTR), len(block), limit,
        )

    def read(self):
        dropped = ctypes.c_size_t()
        frames = self.lib.srb_recording_queue_read(
            self.handle, self.buffer.ctypes.data_as(_FLOAT_PTR), len(self.buffer), ctypes.byref(dropped),
        )
        return self.buffer[:frames], dropped.value

    def close(self):
        self.lib.srb_recording_queue_close(self.handle)

    def take_drops(self):
        return self.lib.srb_recording_queue_take_drops(self.handle)


class NativeRecordingWriter:
    """Write bounded batches to an open stereo SoundFile and track split boundaries."""

    @classmethod
    def open(cls, sf, source):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            file = int(sf._ffi.cast("uintptr_t", source._file))
            write = int(sf._ffi.cast("uintptr_t", sf._snd.sf_writef_float))
            return cls(_lib, source, file, write)
        except (AttributeError, TypeError, ValueError, MemoryError):
            return None

    def __init__(self, lib, source, file, write):
        self.lib = lib
        self.source = source
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, restype in (
            ("create", [p, p], p), ("destroy", [p], None),
            ("write", [p, _FLOAT_PTR, z, z], ctypes.c_int64),
            ("flush", [p], ctypes.c_int),
        ):
            fn = getattr(lib, "srb_recording_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_recording_create(file, write)
        if not self.handle:
            raise MemoryError("Native recording buffer")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_recording_destroy(handle)

    def write(self, stereo, offset, limit):
        block = np.require(stereo, dtype=np.float32, requirements=["C", "A"])
        if block.ndim != 2 or block.shape[1] != 2 or not 0 <= offset <= len(block):
            raise ValueError("Invalid recording PCM block")
        if self.source.closed:
            raise OSError("Archivo de grabación cerrado")
        block = block[offset:]
        consumed = self.lib.srb_recording_write(
            self.handle, block.ctypes.data_as(_FLOAT_PTR), len(block), limit or 0,
        )
        if consumed < 0:
            raise OSError("Escritura incompleta del archivo de grabación")
        return consumed

    def flush(self):
        if self.source.closed or not self.lib.srb_recording_flush(self.handle):
            raise OSError("Escritura incompleta del archivo de grabación")


class NativeHipTrack:
    """Decode LAME HIP blocks and interleave them in native storage."""

    @classmethod
    def open(cls, lame):
        if _lib is None or sys.platform != "win32":
            return None
        try:
            return cls(_lib, lame)
        except (AttributeError, RuntimeError):
            return None

    def __init__(self, lib, lame):
        self.lib, self.lame = lib, lame
        p, z, i = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int
        for name, args, restype in (
            ("create", [p, p, p], p), ("destroy", [p], None),
            ("feed", [p, ctypes.c_char_p, z], i),
            ("result", [p, ctypes.POINTER(z), ctypes.POINTER(i)], _FLOAT_PTR),
        ):
            fn = getattr(lib, "srb_hip_track_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, restype
                fn._srb_signature_ready = True
        self.handle = lib.srb_hip_track_create(lame.hip_decode_init, lame.hip_decode_exit,
                                                lame.hip_decode1_headers)
        if not self.handle:
            raise RuntimeError("No se pudo inicializar HIP")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_hip_track_destroy(handle)

    def decode(self, source):
        offset = self.lib.srb_mp3_tag_offset
        offset.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        offset.restype = ctypes.c_size_t
        header = source.read(10)
        source.seek(offset(header, len(header)))
        while True:
            data = source.read(4096)
            result = self.lib.srb_hip_track_feed(self.handle, data, len(data))
            if result != 1:
                if result == -4:
                    raise MemoryError("Búfer de audio HIP")
                raise RuntimeError({
                    -2: "Cabecera MP3 no válida",
                    -3: "El MP3 cambia de formato durante la reproducción",
                }.get(result, "Error de decodificación HIP"))
            if not data:
                break
        frames, rate = ctypes.c_size_t(), ctypes.c_int()
        samples = self.lib.srb_hip_track_result(self.handle, ctypes.byref(frames), ctypes.byref(rate))
        if not frames.value or not rate.value:
            raise RuntimeError("LAME no obtuvo muestras de audio")
        return np.ctypeslib.as_array(samples, shape=(frames.value, 2)).copy(), rate.value


_TrackCancelled = ctypes.CFUNCTYPE(ctypes.c_int)


class NativeTrackReader:
    """Own stereo cache and cursor while SoundFile owns the open file handle."""

    @classmethod
    def open(cls, sf, source, first, last, target_rate):
        if sys.platform != "win32" or _lib is None or not source.seekable() or last <= first:
            return None
        try:
            def address(value):
                return int(sf._ffi.cast("uintptr_t", value))

            handle = address(source._file)
            functions = [address(getattr(sf._snd, name)) for name in
                         ("sf_readf_float", "sf_seek", "sf_error")]
            return cls(_lib, source, handle, functions, first, last, target_rate)
        except (AttributeError, TypeError, ValueError, MemoryError):
            return None

    def __init__(self, lib, source, file_handle, functions, first, last, target_rate):
        self.lib = lib
        self.source = source
        p, z = ctypes.c_void_p, ctypes.c_size_t
        for name, args, result in (
            ("create", [p, p, p, p, z, z, z, z, ctypes.c_int], p),
            ("destroy", [p], None),
            ("read", [p, _FLOAT_PTR, z, z], ctypes.c_int64),
        ):
            fn = getattr(lib, "srb_track_reader_" + name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        frames = last - first
        self.total = max(1, round(frames * target_rate / source.samplerate))
        self.handle = lib.srb_track_reader_create(
            file_handle, *functions, first, frames, source.channels, self.total,
            target_rate != source.samplerate,
        )
        if not self.handle:
            raise MemoryError("Native track reader")

    def __del__(self):
        handle = getattr(self, "handle", None)
        if handle:
            self.lib.srb_track_reader_destroy(handle)

    def read(self, pos, count):
        if pos < 0 or count < 0:
            raise ValueError("Invalid track position or frame count")
        count = max(0, min(count, self.total - pos))
        block = np.empty((count, 2), dtype=np.float32)
        if not count:
            return block
        if self.source.closed:
            raise RuntimeError("Archivo de audio cerrado")
        got = self.lib.srb_track_reader_read(self.handle, block.ctypes.data_as(_FLOAT_PTR), pos, count)
        if got == -3:
            raise MemoryError("Búfer de lectura de audio")
        if got < 0:
            raise RuntimeError("Lectura incompleta del archivo de audio")
        return block if got == count else block[:got]


    def scan(self, window, threshold, reverse, cancelled):
        fn = getattr(self.lib, "srb_track_reader_scan", None)
        if fn is None:
            return NotImplemented
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_float, ctypes.c_int,
                           _TrackCancelled]
            fn.restype = ctypes.c_int64
            fn._srb_signature_ready = True
        result = fn(self.handle, window, threshold, reverse, _TrackCancelled(cancelled))
        if result == -3:
            raise MemoryError("Búfer de análisis de audio")
        if result == -2:
            raise RuntimeError("Lectura incompleta durante el análisis de silencio")
        return None if result == -1 else result


def resample_track_window(cache, pos, count, scale, offset, total):
    if cache.dtype == np.float64:
        fn64 = getattr(_lib, "srb_resample_track_window_f64", None)
        if (fn64 is None or cache.ndim != 2 or not cache.flags.c_contiguous or not cache.flags.aligned
                or not len(cache) or count <= 0 or pos < 0 or offset < 0 or total <= 0
                or not np.isfinite(scale) or scale < 0):
            return None
        lo = int(min(pos * scale, total - 1))
        hi = min(int(min((pos + count - 1) * scale, total - 1)) + 1, total - 1)
        if lo < offset or hi >= offset + len(cache):
            return None
        out = np.empty((count, cache.shape[1]), dtype=np.float64)
        ptr, z = _DOUBLE_PTR, ctypes.c_size_t
        if not getattr(fn64, "_srb_signature_ready", False):
            fn64.argtypes = [ptr, ptr, z, z, z, ctypes.c_double, z, z, z]
            fn64.restype = None
            fn64._srb_signature_ready = True
        fn64(out.ctypes.data_as(ptr), cache.ctypes.data_as(ptr), len(cache), cache.shape[1],
             count, scale, pos, offset, total)
        return out
    fn = getattr(_lib, "srb_resample_track_window", None)
    if (fn is None or cache.ndim != 2 or cache.dtype != np.float32
            or not cache.flags.c_contiguous or not cache.flags.aligned
            or not len(cache) or count <= 0 or pos < 0 or offset < 0 or total <= 0
            or not np.isfinite(scale) or scale < 0):
        return None
    lo = min(int(pos * scale), total-1)
    hi = min(int((pos+count-1)*scale)+1, total-1)
    if lo < offset or hi >= offset+len(cache):
        return None
    out = np.empty((count, cache.shape[1]), dtype=np.float32)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t,
                       ctypes.c_double, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), cache.ctypes.data_as(ptr), len(cache), cache.shape[1],
       count, scale, pos, offset, total)
    return out


def scale_audio(block, gain):
    if (block.dtype == np.float64 and block.flags.c_contiguous
            and block.flags.aligned and isinstance(gain, (float, np.float64))):
        fn64 = getattr(_lib, "srb_scale_f64", None)
        if fn64 is not None:
            out = np.empty_like(block)
            if block.size:
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [_DOUBLE_PTR, _DOUBLE_PTR, ctypes.c_size_t, ctypes.c_double]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(_DOUBLE_PTR), block.ctypes.data_as(_DOUBLE_PTR), block.size, gain)
            return out
    if (isinstance(gain, np.ndarray) and block.ndim == 2
            and (block.shape[1] == 2 or block.dtype == np.float64)
            and gain.shape == (len(block), 1)):
        return scale_envelope(block, gain)
    fn = getattr(_lib, "srb_scale_float", None)
    if (fn is None or not np.isscalar(gain) or block.dtype != np.float32 or not block.flags.c_contiguous
            or not block.flags.aligned):
        return block * gain
    out = np.empty_like(block)
    if not block.size:
        return out
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr), block.size, gain)
    return out


def gate_envelope(block, start, end):
    if block.ndim == 2 and block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_gate_envelope_f64", None)
        if fn64 is not None:
            out = np.empty(block.shape, dtype=np.float32)
            if block.size:
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [_FLOAT_PTR, _DOUBLE_PTR, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, ctypes.c_double]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(_FLOAT_PTR), block.ctypes.data_as(_DOUBLE_PTR),
                     len(block), block.shape[1], start, end)
            return out
    fn = getattr(_lib, "srb_gate_envelope", None)
    if (fn is None or block.ndim != 2 or block.dtype != np.float32
            or not block.flags.c_contiguous or not block.flags.aligned):
        return np.ascontiguousarray(block * np.linspace(start, end, len(block), dtype=np.float32)[:, None], dtype=np.float32)
    out = np.empty_like(block)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, ctypes.c_double]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr), len(block), block.shape[1], start, end)
    return out


def stereo_delay_into(out, audio, left, right, pos, dl, dr, feedback, mix):
    fn = getattr(_lib, "srb_stereo_delay", None)
    if (fn is None or audio.ndim != 2 or audio.shape[1] < 2
            or out.shape != (len(audio), 2) or left.ndim != 1 or right.shape != left.shape
            or not (0 <= pos < len(left) and 0 < dl < len(left) and 0 < dr < len(left))
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (out, audio, left, right))
            or not all(a.flags.writeable for a in (out, left, right))):
        return False
    ptr = _FLOAT_PTR
    sz = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, sz, sz, ptr, ptr, sz, sz, sz, sz, ctypes.c_float, ctypes.c_float, ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio), audio.shape[1],
       left.ctypes.data_as(ptr), right.ctypes.data_as(ptr), len(left), pos, dl, dr,
       feedback, 1.0-mix, mix)
    return True


def reverb_allpass_into(out, audio, buffer, pos, feedback):
    fn = getattr(_lib, "srb_reverb_allpass", None)
    if (fn is None or audio.ndim != 1 or out.shape != audio.shape or buffer.ndim != 1
            or not 0 <= pos < len(buffer)
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (out, audio, buffer))
            or not out.flags.writeable or not buffer.flags.writeable):
        return False
    ptr = _FLOAT_PTR
    sz = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, sz, ptr, sz, sz, ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio),
       buffer.ctypes.data_as(ptr), len(buffer), pos, feedback)
    return True


def reverb_comb_into(out, audio, buffer, pos, feedback, damp, state):
    fn = getattr(_lib, "srb_reverb_comb", None)
    if (fn is None or audio.ndim != 1 or out.shape != audio.shape or buffer.ndim != 1
            or not 0 <= pos < len(buffer)
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (out, audio, buffer))
            or not out.flags.writeable or not buffer.flags.writeable):
        return None
    ptr = _FLOAT_PTR
    sz = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, sz, ptr, sz, sz, ctypes.c_float, ctypes.c_double, ctypes.c_double]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    return fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio),
              buffer.ctypes.data_as(ptr), len(buffer), pos, feedback, damp, state)

def reverb_comb_accumulate(out, audio, buffer, pos, feedback, damp, state):
    fn = getattr(_lib, "srb_reverb_comb_accumulate", None)
    if (fn is None or audio.ndim != 1 or out.shape != audio.shape or buffer.ndim != 1
            or not 0 <= pos < len(buffer)
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (out, audio, buffer))
            or not out.flags.writeable or not buffer.flags.writeable):
        return None
    ptr = _FLOAT_PTR
    sz = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, sz, ptr, sz, sz, ctypes.c_float, ctypes.c_double, ctypes.c_double]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    return fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio),
              buffer.ctypes.data_as(ptr), len(buffer), pos, feedback, damp, state)


class _ReverbFilterState(ctypes.Structure):
    _fields_ = [
        ("buffer", _FLOAT_PTR),
        ("delay", ctypes.c_size_t),
        ("position", ctypes.c_size_t),
        ("history", ctypes.c_double),
        ("feedback", ctypes.c_float),
    ]


def process_reverb(audio, effect, delay, feedback, damping, normalization, w1, w2, dry, wet):
    fn = getattr(_lib, "srb_reverb_process", None)
    if (fn is None or audio.ndim != 2 or audio.shape[1] != 2 or audio.dtype != np.float32
            or not audio.flags.c_contiguous or not audio.flags.aligned):
        return None

    def filter_states(filters):
        return (_ReverbFilterState * len(filters))(*(
            _ReverbFilterState(f.buffer.ctypes.data_as(_FLOAT_PTR), f.delay, f.pos,
                               getattr(f, "filter_state", 0.0), getattr(f, "feedback", 0.0))
            for f in filters
        ))

    combs = effect.combs_l + effect.combs_r
    output = (effect.out_ap_l1, effect.out_ap_l2, effect.out_ap_r1, effect.out_ap_r2)
    input_states = filter_states(effect.input_diffusers)
    comb_states = filter_states(combs)
    output_states = filter_states(output)
    ptr, z = _FLOAT_PTR, ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = ([ptr, ptr, z, ptr, z, z, z]
                       + [ctypes.POINTER(_ReverbFilterState)] * 3 + [ptr] * 4
                       + [ctypes.c_float, ctypes.c_double] + [ctypes.c_float] * 5)
        fn.restype = None
        fn._srb_signature_ready = True
    out = np.empty_like(audio)
    frames = len(audio)
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), frames,
       effect.predelay_buf.ctypes.data_as(ptr), effect.max_predelay, effect.predelay_pos, delay,
       input_states, comb_states, output_states,
       effect._diff_work[0].ctypes.data_as(ptr), effect._diff_work[1].ctypes.data_as(ptr),
       effect._acc_l.ctypes.data_as(ptr), effect._acc_r.ctypes.data_as(ptr),
       feedback, damping, normalization, w1, w2, dry, wet)
    effect.predelay_pos = (effect.predelay_pos + frames) % effect.max_predelay
    for filters, states in ((effect.input_diffusers, input_states), (output, output_states)):
        for f, state in zip(filters, states):
            f.pos = state.position
    for f, state in zip(combs, comb_states):
        f.pos = state.position
        f.filter_state = state.history
    return out


def reverb_predelay(audio, buffer, pos, delay):
    fn = getattr(_lib, "srb_reverb_predelay", None)
    if (fn is None or audio.ndim != 2 or audio.shape[1] != 2 or buffer.ndim != 1
            or not 0 <= pos < len(buffer) or not 0 <= delay < len(buffer)
            or len(audio)+delay > len(buffer) or not buffer.flags.writeable
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (audio, buffer))):
        return None
    out = np.empty(len(audio), dtype=np.float32)
    ptr = _FLOAT_PTR
    sz = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, sz, ptr, sz, sz, sz]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), len(audio), buffer.ctypes.data_as(ptr), len(buffer), pos, delay)
    return out


def reverb_mix(audio, left, right, w1, w2, dry, wet):
    fn = getattr(_lib, "srb_reverb_mix", None)
    if (fn is None or audio.ndim != 2 or audio.shape[1] != 2
            or left.shape != (len(audio),) or right.shape != left.shape
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (audio, left, right))):
        return None
    out = np.empty_like(audio)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ptr, ptr, ptr, ctypes.c_size_t] + [ctypes.c_float]*4
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr), audio.ctypes.data_as(ptr), left.ctypes.data_as(ptr), right.ctypes.data_as(ptr), len(audio), w1, w2, dry, wet)
    return out


def gate_rms(block):
    if block.ndim == 2 and block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_gate_rms_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t]
                fn64.restype = ctypes.c_double
                fn64._srb_signature_ready = True
            return fn64(block.ctypes.data_as(_DOUBLE_PTR), block.size)
    fn = getattr(_lib, "srb_gate_rms", None)
    if not block.size:
        return 0.0
    if (fn is None or block.dtype != np.float32 or not block.flags.c_contiguous or not block.flags.aligned):
        return float(np.sqrt(np.einsum('ij,ij->', block, block) / block.size + 1e-12))
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr, ctypes.c_size_t]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    return fn(block.ctypes.data_as(ptr), block.size)


def process_noise_gate(data, sample_rate, threshold_db, attack_ms, hold_ms,
                       release_ms, reduction_db, gain, hold_samples):
    fn = getattr(_lib, "srb_noise_gate", None)
    if (fn is None or data.ndim != 2 or data.shape[1] != 2 or not len(data)
            or data.dtype != np.float32 or not data.flags.c_contiguous or not data.flags.aligned):
        return None
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = ([_FLOAT_PTR, _FLOAT_PTR, ctypes.c_size_t] + [ctypes.c_double] * 6
                       + [_DOUBLE_PTR, _DOUBLE_PTR])
        fn.restype = ctypes.c_int
        fn._srb_signature_ready = True
    out = np.empty_like(data)
    current_gain = ctypes.c_double(gain)
    remaining = ctypes.c_double(hold_samples)
    changed = fn(out.ctypes.data_as(_FLOAT_PTR), data.ctypes.data_as(_FLOAT_PTR), len(data),
                 sample_rate, threshold_db, attack_ms, hold_ms, release_ms, reduction_db,
                 ctypes.byref(current_gain), ctypes.byref(remaining))
    return (out if changed else data), current_gain.value, int(remaining.value)


def receiver_state(previous, gain, frames, enabled, missing, peak, threshold, limit, fade_frames):
    fn = getattr(_lib, "srb_receiver_state", None)
    if fn is None or min(previous, frames) < 0 or previous + frames > ctypes.c_size_t(-1).value:
        return None
    size = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.POINTER(size), _DOUBLE_PTR, size, ctypes.c_int, ctypes.c_int,
                       ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double]
        fn.restype = ctypes.c_int
        fn._srb_signature_ready = True
    count, current = size(previous), ctypes.c_double(gain)
    silent = fn(ctypes.byref(count), ctypes.byref(current), frames, enabled, missing,
                peak, threshold, limit, fade_frames)
    return count.value, bool(silent), current.value


def duck_ramp(current, target, down_ms, up_ms, frames, rate, floor=0.0):
    fn = getattr(_lib, "srb_duck_ramp", None)
    if fn is None or rate <= 0:
        duration = down_ms if target < current else up_ms
        if duration <= 0 or current == target:
            return target, target
        step = frames * 1000.0 * max(1e-6, 1.0-min(floor,current,target))/(rate*duration)
        return current, max(target,current-step) if target < current else min(target,current+step)
    start = ctypes.c_double()
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.c_double]*7 + [_DOUBLE_PTR]
        fn.restype = ctypes.c_double
        fn._srb_signature_ready = True
    end = fn(current,target,down_ms,up_ms,frames,rate,floor,ctypes.byref(start))
    return start.value, end


def relay_fade_inplace(audio, remaining, total):
    fn = getattr(_lib, "srb_relay_fade", None)
    if (fn is not None and total > 0 and audio.ndim == 2 and audio.shape[1] == 2
            and audio.dtype == np.float32 and audio.flags.c_contiguous
            and audio.flags.aligned and audio.flags.writeable):
        ptr = _FLOAT_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_double, ctypes.c_double]
            fn.restype = None
            fn._srb_signature_ready = True
        fn(audio.ctypes.data_as(ptr), len(audio), remaining, total)
    else:
        gain = np.clip((remaining - np.arange(1, len(audio) + 1)) / total, 0, 1).astype(np.float32)
        audio *= gain[:, None]


def tone_loudest_channel(a):
    if not a.size:
        return 0
    if a.ndim == 2 and a.dtype == np.float32 and a.flags.c_contiguous and a.flags.aligned:
        fn32 = getattr(_lib, "srb_tone_loudest_channel_f32", None)
        if fn32 is not None:
            if not getattr(fn32, "_srb_signature_ready", False):
                fn32.argtypes = [_FLOAT_PTR, ctypes.c_size_t, ctypes.c_size_t]
                fn32.restype = ctypes.c_size_t
                fn32._srb_signature_ready = True
            return int(fn32(a.ctypes.data_as(_FLOAT_PTR), len(a), a.shape[1]))
    fn = getattr(_lib, "srb_tone_loudest_channel", None)
    if (fn is not None and a.ndim == 2 and a.size and a.dtype == np.float64
            and a.flags.c_contiguous and a.flags.aligned):
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_size_t]
            fn.restype = ctypes.c_size_t
            fn._srb_signature_ready = True
        return int(fn(a.ctypes.data_as(ptr), len(a), a.shape[1]))
    return int(np.argmax(np.mean(a*a, axis=0)))


def tone_energy(a, mean=False):
    if not a.size:
        return 0.0
    if a.ndim == 1 and a.dtype == np.float32 and a.flags.c_contiguous and a.flags.aligned:
        fn32 = getattr(_lib, "srb_tone_energy_f32", None)
        if fn32 is not None:
            if not getattr(fn32, "_srb_signature_ready", False):
                fn32.argtypes = [_FLOAT_PTR, ctypes.c_size_t]
                fn32.restype = ctypes.c_double
                fn32._srb_signature_ready = True
            energy = fn32(a.ctypes.data_as(_FLOAT_PTR), a.size)
            return np.float32(energy / a.size if mean else energy)
    fn = getattr(_lib, "srb_tone_energy", None)
    if (fn is not None and a.ndim == 1 and a.size and a.dtype == np.float64
            and a.flags.c_contiguous and a.flags.aligned):
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t]
            fn.restype = ctypes.c_double
            fn._srb_signature_ready = True
        result = fn(a.ctypes.data_as(ptr), len(a))
        return result / len(a) if mean else result
    return np.mean(a*a) if mean else np.dot(a,a)


def tone_prepare(x, window):
    if not x.size and x.shape == window.shape:
        return x * window, 0.0
    if (x.ndim == 1 and x.shape == window.shape
            and all(a.dtype == np.float32 and a.flags.c_contiguous and a.flags.aligned
                    for a in (x, window))):
        fn32 = getattr(_lib, "srb_tone_prepare_f32", None)
        if fn32 is not None:
            out = np.empty_like(x)
            ptr = _FLOAT_PTR
            if not getattr(fn32, "_srb_signature_ready", False):
                fn32.argtypes = [ptr, ptr, ptr, ctypes.c_size_t]
                fn32.restype = ctypes.c_double
                fn32._srb_signature_ready = True
            energy = fn32(x.ctypes.data_as(ptr), window.ctypes.data_as(ptr),
                          out.ctypes.data_as(ptr), x.size)
            return out, np.float32(energy)
    fn = getattr(_lib, "srb_tone_prepare", None)
    if (fn is not None and x.ndim == 1 and x.size and x.shape == window.shape
            and all(a.dtype == np.float64 and a.flags.c_contiguous and a.flags.aligned
                    for a in (x, window))):
        out = np.empty_like(x)
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ptr, ptr, ctypes.c_size_t]
            fn.restype = ctypes.c_double
            fn._srb_signature_ready = True
        energy = fn(x.ctypes.data_as(ptr), window.ctypes.data_as(ptr),
                    out.ctypes.data_as(ptr), len(x))
        return out, energy
    centered = x-x.mean()
    return centered*window, np.mean(centered*centered)


class ToneSampleBuffer:
    """Reusable contiguous double-precision storage for overlapping windows."""
    def __init__(self, capacity, dtype=np.float64):
        self.data = np.empty(max(1, int(capacity)), dtype=dtype)
        self.start = self.end = 0

    def __len__(self):
        return self.end - self.start

    def append(self, samples):
        n = len(samples)
        if not n:
            return
        if isinstance(samples, np.ndarray) and np.may_share_memory(samples, self.data):
            samples = samples.copy()
        if self.end+n > len(self.data):
            used = len(self)
            if used+n > len(self.data):
                data = np.empty(max(used+n, len(self.data)*2), dtype=self.data.dtype)
                data[:used] = self.data[self.start:self.end]
                self.data = data
            else:
                fn = getattr(_lib, "srb_tone_buffer_compact", None)
                if fn is not None and self.data.dtype in (np.dtype(np.float32),np.dtype(np.float64)):
                    if not getattr(fn, "_srb_signature_ready", False):
                        fn.argtypes = [ctypes.c_void_p]+[ctypes.c_size_t]*3
                        fn.restype = None
                        fn._srb_signature_ready = True
                    fn(self.data.ctypes.data,self.start,used,self.data.itemsize)
                else:
                    self.data[:used] = self.data[self.start:self.end]
            self.start, self.end = 0, used
        fn = getattr(_lib, "srb_tone_buffer_append", None)
        if (fn is not None and isinstance(samples,np.ndarray) and samples.ndim==1
                and samples.dtype==self.data.dtype and samples.flags.c_contiguous
                and samples.dtype in (np.dtype(np.float32),np.dtype(np.float64))):
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.c_void_p,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_size_t]
                fn.restype = None
                fn._srb_signature_ready = True
            fn(self.data.ctypes.data+self.end*self.data.itemsize,samples.ctypes.data,n,self.data.itemsize)
        else:
            self.data[self.end:self.end+n] = samples
        self.end += n

    def window(self, n, hop):
        if not 0 <= n <= len(self) or not 0 <= hop <= len(self):
            raise ValueError("Invalid tone analysis window")
        out = self.data[self.start:self.start+n]
        self.start += hop
        return out


_FADE_CURVES = {"power": 1, "log": 2, "fast": 3, "smooth": 4}


class DeckTimeline:
    """Control the audio clock, cancellation and one-shot overlap per track."""

    def __init__(self, rate, total, paced, reserve, stop_event):
        self.handle = None
        self.lib = _lib if sys.platform == "win32" else None
        if self.lib is not None:
            p, z, d, i = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_double, ctypes.c_int
            try:
                for name, args, restype in (
                    ("create", [d, z, i, d], p), ("destroy", [p], None), ("stop", [p], None),
                    ("advance", [p, z, d, i, ctypes.POINTER(z)], i), ("finish", [p], i),
                ):
                    fn = getattr(self.lib, "srb_deck_timeline_" + name)
                    if not getattr(fn, "_srb_signature_ready", False):
                        fn.argtypes, fn.restype = args, restype
                        fn._srb_signature_ready = True
                self.handle = self.lib.srb_deck_timeline_create(rate, total, paced, reserve)
            except AttributeError:
                pass
        self._stop = stop_event
        self._rate = rate
        self._total = total
        self._paced = paced
        self._reserve = reserve
        self._deadline = time.perf_counter() - reserve
        self._position = 0
        self._transition_sent = False

    def __del__(self):
        if self.handle:
            self.lib.srb_deck_timeline_destroy(self.handle)

    def stop(self):
        self._stop.set()
        if self.handle:
            self.lib.srb_deck_timeline_stop(self.handle)

    def advance(self, frames, overlap, can_signal):
        if self.handle:
            position = ctypes.c_size_t()
            result = self.lib.srb_deck_timeline_advance(
                self.handle, frames, overlap, can_signal, ctypes.byref(position),
            )
            return None if result < 0 else (position.value, result == 1)
        if self._stop.is_set():
            return None
        if self._paced:
            self._deadline += frames / self._rate
            if self._stop.wait(max(0.0, self._deadline - time.perf_counter())):
                return None
        self._position += frames
        overlap = min(max(0.0, overlap), self._total / self._rate / 2)
        transition = (can_signal and not self._transition_sent and overlap > 0
                      and self._total - self._position <= (overlap + self._reserve) * self._rate)
        self._transition_sent |= transition
        return self._position, transition

    def finish(self):
        if self.handle:
            return bool(self.lib.srb_deck_timeline_finish(self.handle))
        if self._reserve:
            self._stop.wait(max(0.0, self._deadline + self._reserve - time.perf_counter()))
        return not self._stop.is_set()


def process_deck_audio(raw, duck, target, volume, pos, total, fade_in, fade_out, curve):
    fn = getattr(_lib, "srb_deck_audio", None)
    if (fn is not None and raw.ndim == 2 and raw.shape[1] == 2 and raw.dtype == np.float32
            and raw.flags.c_contiguous and raw.flags.aligned):
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = ([_FLOAT_PTR, _FLOAT_PTR, ctypes.c_size_t] + [ctypes.c_double] * 7
                           + [ctypes.c_int])
            fn.restype = ctypes.c_double
            fn._srb_signature_ready = True
        out = np.empty_like(raw)
        duck = fn(out.ctypes.data_as(_FLOAT_PTR), raw.ctypes.data_as(_FLOAT_PTR), len(raw),
                  duck, target, volume, pos, total, fade_in, fade_out, _FADE_CURVES.get(curve, 0))
        return out, duck
    duck += (target - duck) * 0.15
    out = scale_audio(raw, duck * volume)
    if (fade_in > 0 and pos < fade_in) or (fade_out > 0 and pos + len(out) >= total - fade_out):
        player_fade_inplace(out, pos, total, fade_in, fade_out, curve)
    return out, duck


def player_fade_inplace(audio, pos, total, fade_in, fade_out, curve):
    fn = getattr(_lib, "srb_player_fade", None)
    if (fn is not None and audio.ndim == 2 and audio.shape[1] == 2
            and audio.dtype == np.float32 and audio.flags.c_contiguous
            and audio.flags.aligned and audio.flags.writeable):
        ptr = _FLOAT_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t, ctypes.c_double, ctypes.c_double,
                           ctypes.c_double, ctypes.c_double, ctypes.c_int]
            fn.restype = None
            fn._srb_signature_ready = True
        fn(audio.ctypes.data_as(ptr), len(audio), pos, total, fade_in, fade_out,
           _FADE_CURVES.get(curve, 0))
        return
    indices = np.arange(pos, pos + len(audio), dtype=np.float64)
    envelope = np.ones(len(audio), dtype=np.float64)
    if fade_in > 0:
        envelope = np.minimum(envelope, indices / fade_in)
    if fade_out > 0:
        envelope = np.minimum(envelope, (total - 1 - indices) / fade_out)
    np.clip(envelope, 0, 1, out=envelope)
    envelope = envelope.astype(np.float32)
    if curve == "power":
        np.sin(envelope * (np.pi / 2), out=envelope)
    elif curve == "log":
        np.log10(1 + 9 * envelope, out=envelope)
    elif curve == "fast":
        np.square(envelope, out=envelope)
    elif curve == "smooth":
        envelope = envelope * envelope * (3 - 2 * envelope)
    audio *= envelope[:, None]


def virtual_tone(pos, count, tone, pause, freqs, rate, volume, ramp):
    fn = getattr(_lib, "srb_virtual_tone", None)
    if fn is None or min(pos, count, tone, pause, ramp) < 0 or rate <= 0:
        return None
    frequencies = np.require(freqs, dtype=np.float64, requirements=["C", "A"])
    if not frequencies.size:
        return np.zeros((count, 2), dtype=np.float32)
    if frequencies.ndim != 2 or frequencies.shape[1] not in (1, 2):
        return None
    out = np.empty((count, 2), dtype=np.float32)
    fp = _FLOAT_PTR
    dp = _DOUBLE_PTR
    z = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [fp, z, z, z, z, dp, z, z, ctypes.c_double, ctypes.c_double, z]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(fp), count, pos, tone, pause,
       frequencies.ctypes.data_as(dp), len(frequencies), frequencies.shape[1],
       rate, volume, ramp)
    return out


def one_pole_lowpass(data, alpha, state):
    fn = getattr(_lib, "srb_one_pole_lowpass", None)
    if fn is None or data.ndim != 2 or not len(data) or not data.shape[1]:
        return None
    if data.dtype != np.float32 or not data.flags.c_contiguous or not data.flags.aligned:
        return None
    if not 0 < alpha < .9999:
        return None
    state = np.array(state, dtype=np.float64, order="C", copy=True)
    if state.shape != (data.shape[1],):
        return None
    out = np.empty_like(data)
    fp = _FLOAT_PTR
    dp = _DOUBLE_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [fp, fp, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_double, dp]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(fp), data.ctypes.data_as(fp), len(data),
       data.shape[1], alpha, state.ctypes.data_as(dp))
    return out, state


def modulated_delay_ring(data, ring, cursor, sr, phase, rate, depth, delay, width, mix):
    fn = getattr(_lib, "srb_modulated_delay_ring", None)
    if fn is None:
        return None
    for a in (data, ring):
        if a.ndim != 2 or a.shape[1] != 2 or a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned:
            return None
    if len(ring) < 3 or not ring.flags.writeable or not 0 <= cursor < len(ring):
        return None
    if sr <= 0 or not np.isfinite([sr, phase, rate, depth, delay, width, mix]).all():
        return None
    out = np.empty_like(data)
    fp = _FLOAT_PTR
    sp = ctypes.POINTER(ctypes.c_size_t)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [fp, fp, fp, ctypes.c_size_t, ctypes.c_size_t, sp] + [ctypes.c_double]*7
        fn.restype = None
        fn._srb_signature_ready = True
    index = ctypes.c_size_t(cursor)
    fn(out.ctypes.data_as(fp), data.ctypes.data_as(fp), ring.ctypes.data_as(fp),
       len(ring), len(data), ctypes.byref(index), sr, phase, rate, depth, delay, width, mix)
    return out, index.value


def input_stereo_gain(data, gain):
    if data.dtype == np.float64 and data.ndim in (1, 2) and data.flags.c_contiguous and data.flags.aligned:
        fn64 = getattr(_lib, "srb_input_stereo_gain_f64", None)
        channels = 1 if data.ndim == 1 else data.shape[1]
        if fn64 is not None and channels > 0:
            if channels == 2 and gain == 1.0:
                return data
            out = np.empty((len(data), 2), dtype=np.float64)
            if out.size:
                ptr, z = _DOUBLE_PTR, ctypes.c_size_t
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [ptr, ptr, z, z, ctypes.c_double]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(ptr), data.ctypes.data_as(ptr), len(data), channels, gain)
            return out
    fn = getattr(_lib, "srb_input_stereo_gain", None)
    if fn is None or data.ndim not in (1,2) or data.dtype != np.float32 or not data.flags.c_contiguous or not data.flags.aligned:
        return None
    channels = 1 if data.ndim == 1 else data.shape[1]
    if channels < 1:
        return None
    if channels == 2 and gain == 1.0:
        return data
    out = np.empty((len(data),2), dtype=np.float32)
    if not out.size:
        return out
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ptr,ctypes.c_size_t,ctypes.c_size_t,ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr),data.ctypes.data_as(ptr),len(data),channels,gain)
    return out


def stereo_to_mono_into(out, data):
    if (data.ndim == 2 and data.shape[1] == 2 and out.shape in ((len(data),), (len(data), 1))
            and all(a.dtype == np.float64 and a.flags.c_contiguous and a.flags.aligned for a in (out, data))
            and out.flags.writeable and not np.may_share_memory(out, data)):
        fn64 = getattr(_lib, "srb_stereo_to_mono_f64", None)
        if fn64 is not None:
            if len(data):
                ptr = _DOUBLE_PTR
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [ptr, ptr, ctypes.c_size_t]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(ptr), data.ctypes.data_as(ptr), len(data))
            return True
    fn = getattr(_lib, "srb_stereo_to_mono", None)
    if (fn is None or data.ndim != 2 or data.shape[1] != 2
            or out.shape not in ((len(data),), (len(data),1))
            or any(a.dtype != np.float32 or not a.flags.c_contiguous or not a.flags.aligned for a in (out,data))
            or not out.flags.writeable or np.may_share_memory(out,data)):
        return False
    if not len(data):
        return True
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ptr,ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr),data.ctypes.data_as(ptr),len(data))
    return True


class NativeCaptureQueue:
    """Bounded capture queue; callers retain their existing locks."""
    def __init__(self, channels, capacity=8):
        if _lib is None or channels not in (1, 2) or capacity < 1:
            raise RuntimeError("Native capture unavailable")
        self.lib = _lib
        self.channels = channels
        p, z = ctypes.c_void_p, ctypes.c_size_t
        f = _FLOAT_PTR
        for name, args, result in (
            ("create", [z,z], p), ("destroy", [p], None),
            ("clear", [p], None), ("chunks", [p], z), ("head", [p], z),
            ("append", [p,f,z], ctypes.c_int), ("read", [p,f,z], z)):
            fn = getattr(self.lib, "srb_capture_"+name)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        self._read_block = getattr(self.lib, "srb_capture_read_block", None)
        self._wait = getattr(self.lib, "srb_capture_wait", None)
        self._interrupt = getattr(self.lib, "srb_capture_interrupt", None)
        for fn, args, result in (
            (self._read_block, [p, f, z], z),
            (self._wait, [p], None), (self._interrupt, [p], None),
        ):
            if fn is not None and not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes, fn.restype = args, result
                fn._srb_signature_ready = True
        self.native_stream = False
        self.handle = self.lib.srb_capture_create(channels,capacity)
        if not self.handle:
            raise MemoryError("Native capture queue")
        # Reuse worker-side storage: popleft must not allocate an ndarray per block.
        self._scratch = np.empty((8192,self.channels),dtype=np.float32)

    def __del__(self):
        if getattr(self,"handle",None):
            self.lib.srb_capture_destroy(self.handle)
            self.handle = None

    def __len__(self):
        return self.lib.srb_capture_chunks(self.handle)

    def clear(self):
        self.lib.srb_capture_clear(self.handle)

    def append(self, data):
        data = np.require(data,dtype=np.float32,requirements=["C","A"])
        if data.ndim != 2 or data.shape[1] != self.channels:
            raise ValueError("Invalid capture channels")
        if not self.lib.srb_capture_append(self.handle,data.ctypes.data_as(_FLOAT_PTR),len(data)):
            raise MemoryError("Native capture append")

    def read_into(self, out):
        if (out.ndim != 2 or out.shape[1] != self.channels or out.dtype != np.float32
                or not out.flags.c_contiguous or not out.flags.aligned or not out.flags.writeable):
            raise ValueError("Invalid capture destination")
        if not len(out):
            return 0
        return self.lib.srb_capture_read(self.handle,out.ctypes.data_as(_FLOAT_PTR),len(out))

    def open_portaudio_stream(self, sd, **options):
        if self._read_block is None or self._wait is None or self._interrupt is None:
            return None
        callback = getattr(self.lib, "srb_portaudio_input_callback", None)
        stream = _open_portaudio_stream(sd, self, "input", callback, options)
        self.native_stream = stream is not None
        return stream

    def open_monitor_stream(self, sd, **options):
        if self.channels != 2 or options["channels"] not in (1, 2):
            return None
        name = "mono" if options["channels"] == 1 else "stereo"
        callback = getattr(self.lib, "srb_portaudio_monitor_" + name, None)
        return _open_portaudio_stream(sd, self, "output", callback, options)

    def wait(self):
        self._wait(self.handle)

    def interrupt(self):
        if self.native_stream:
            self._interrupt(self.handle)

    def popleft(self):
        if self._read_block is not None:
            while True:
                frames = self._read_block(
                    self.handle, self._scratch.ctypes.data_as(_FLOAT_PTR), len(self._scratch))
                if not frames:
                    raise IndexError("Empty capture queue")
                if frames <= len(self._scratch):
                    return self._scratch[:frames]
                self._scratch = np.empty((max(frames, len(self._scratch) * 2), self.channels),
                                         dtype=np.float32)
        if not len(self):
            raise IndexError("Empty capture queue")
        frames = self.lib.srb_capture_head(self.handle)
        if frames > len(self._scratch):
            # Grow only when a larger capture block arrives, then reuse storage.
            self._scratch = np.empty((max(frames, len(self._scratch) * 2), self.channels), dtype=np.float32)
        out = self._scratch[:frames]
        done = self.read_into(out)
        if done != frames:
            raise RuntimeError("Incomplete native capture block")
        return out


def loudest_channel(src):
    if not src.size:
        return 0
    fn = getattr(_lib, "srb_loudest_stereo_channel", None)
    if (fn is not None and src.ndim == 2 and src.shape[1] == 2
            and src.dtype == np.float32 and src.flags.c_contiguous
            and src.flags.aligned and len(src)):
        ptr = _FLOAT_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_size_t]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(src.ctypes.data_as(ptr), len(src))
    if src.ndim == 2 and src.dtype in (np.dtype(np.float32), np.dtype(np.float64)):
        return tone_loudest_channel(src)
    return int(np.argmax(np.mean(src * src, axis=0)))


def dtmf_key_index(p, energy, threshold, total):
    fn = getattr(_lib, "srb_dtmf_key", None)
    if fn is not None and p.shape == (8,) and p.dtype == np.float64 and p.flags.c_contiguous and p.flags.aligned and np.isfinite(p).all():
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr, ctypes.c_double, ctypes.c_double, ctypes.c_double]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(p.ctypes.data_as(ptr), energy, threshold, total)
    lo, hi = np.argmax(p[:4]), np.argmax(p[4:])+4
    a, b = p[lo], p[hi]
    if energy >= threshold and min(a,b)>0 and .16 < a/b < 6.3 and a > 4*np.max(np.delete(p[:4],lo)) and b > 4*np.max(np.delete(p[4:],hi-4)) and a+b > .18*total:
        return int(lo*4+hi-4)
    return -1


def mf_pair_valid(p, total, floor):
    fn = getattr(_lib, "srb_mf_pair_valid", None)
    if fn is not None and len(p) == 2:
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_double]*4
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return bool(fn(float(p[0]), float(p[1]), total, floor))
    return total > floor and min(p) > .08*total and sum(p) > .25*total


def low_mf_key_index(p, energy, threshold, total):
    fn = getattr(_lib, "srb_low_mf_key", None)
    if fn is not None and p.ndim == 1 and p.dtype == np.float64 and p.flags.c_contiguous and p.flags.aligned and len(p) and np.isfinite(p).all():
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [_DOUBLE_PTR, ctypes.c_size_t] + [ctypes.c_double]*3
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(p.ctypes.data_as(_DOUBLE_PTR), len(p), energy, threshold, total)
    if total > 0 and energy >= threshold and len(p) and max(p) > .18*total:
        return int(np.argmax(p))
    return -1


def dtmf_debounce(state, key, required, max_gap):
    fn = getattr(_lib, "srb_dtmf_debounce", None)
    if fn is not None and 1 <= required < 2147483647 and 1 <= max_gap < 2147483647:
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_int]*3 + [ctypes.POINTER(ctypes.c_int)]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(key, required, max_gap, state)
    if key == state[0]:
        state[1] = min(required, state[1]+1)
    else:
        state[0], state[1] = key, 1
    state[3] = min(max_gap+1, state[3]+1)
    result = int(state[3] > max_gap)
    if state[1] >= (required if key >= 0 else 1) and key != state[2]:
        state[2] = key
        if key >= 0:
            state[3] = 0
            result |= 2
    return result


def low_mf_step(state, key, freqs, dt, gap, duration, minimum):
    fn = getattr(_lib, "srb_low_mf_step", None)
    if fn is not None:
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_double, ptr, ctypes.c_size_t] + [ctypes.c_double]*4 + [ptr]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return bool(fn(key, freqs, len(freqs), dt, gap, duration, minimum, state))
    if key != state[4]:
        state[1], state[3], state[4] = 0., 0., key
    if state[0]:
        state[2] += dt
        if state[2] > gap+duration:
            state[0] = 0.
    if key == freqs[int(state[0])] and not state[3]:
        state[1] += dt
        if state[1]+1e-9 >= minimum:
            state[3], state[0], state[2] = 1., state[0]+1, 0.
            if state[0] == len(freqs):
                state[0] = 0.
                return True
    return False


class DTMFSequence:
    """Streaming prefix matcher; successful matches reset as before."""
    def __init__(self, code):
        keys = "123A456B789C*0#D"
        values = [keys.find(ch) for ch in code]
        self.target = (ctypes.c_int*len(values))(*values)
        self.prefix = (ctypes.c_size_t*len(values))()
        fn = getattr(_lib, "srb_dtmf_prefix_build", None)
        if fn is not None:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_size_t), ctypes.c_size_t]
                fn.restype = None
                fn._srb_signature_ready = True
            fn(self.target, self.prefix, len(values))
        else:
            for i in range(1, len(values)):
                j = self.prefix[i-1]
                while j and values[i] != values[j]:
                    j = self.prefix[j-1]
                self.prefix[i] = j + int(values[i] == values[j])

        self.pos = 0

    def step(self, key, flags):
        native = getattr(_lib, "srb_dtmf_sequence_step", None)
        if native is not None:
            if not getattr(native, "_srb_signature_ready", False):
                sp = ctypes.POINTER(ctypes.c_size_t)
                native.argtypes = [ctypes.POINTER(ctypes.c_int), sp, ctypes.c_size_t, sp, ctypes.c_int, ctypes.c_int]
                native.restype = ctypes.c_int
                native._srb_signature_ready = True
            pos = ctypes.c_size_t(self.pos)
            result = native(self.target, self.prefix, len(self.target), ctypes.byref(pos), key, flags)
            self.pos = pos.value
            return bool(result)
        if flags & 1:
            self.pos = 0
        n = len(self.target)
        if not (flags & 2) or not n:
            return False
        fn = getattr(_lib, "srb_dtmf_prefix_step", None)
        if fn is not None:
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_size_t), ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int]
                fn.restype = ctypes.c_size_t
                fn._srb_signature_ready = True
            self.pos = fn(self.target,self.prefix,n,self.pos,key)
        else:
            while self.pos and self.target[self.pos] != key:
                self.pos = self.prefix[self.pos-1]
            if self.target[self.pos] == key:
                self.pos += 1
        if self.pos == n:
            self.pos = 0
            return True
        return False


def local_dtmf_key(p, energy, threshold, total):
    fn = getattr(_lib, "srb_local_dtmf_key", None)
    if fn is not None and p.shape == (8,) and p.dtype == np.float64 and p.flags.c_contiguous and p.flags.aligned and np.isfinite(p).all():
        ptr = _DOUBLE_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr]+[ctypes.c_double]*3
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(p.ctypes.data_as(ptr),energy,threshold,total)
    if total>0 and energy>=threshold:
        lo,hi = int(np.argmax(p[:4])),int(np.argmax(p[4:8]))+4
        if min(p[lo],p[hi])>.05*total and p[lo]>3*max(np.delete(p[:4],lo)) and p[hi]>3*max(np.delete(p[4:8],hi-4)):
            return lo*4+hi-4
    return -1


def local_dtmf_step(state,key,now,gap,required):
    fn = getattr(_lib,"srb_local_dtmf_step",None)
    if fn is not None:
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ctypes.c_int]+[ctypes.c_double]*3+[_DOUBLE_PTR]
            fn.restype = ctypes.c_int
            fn._srb_signature_ready = True
        return fn(key,now,gap,required,state)
    flags = int(now-state[3]>gap)
    if key==state[0]:
        state[1]+=1
    else:
        state[0],state[1]=key,1
    if state[1]>=(required if key>=0 else 1) and key!=state[2]:
        state[2]=key
        if key>=0:
            state[3]=now
            flags|=2
    return flags


class DTMFRuleMatcher:
    def __init__(self, codes):
        self.codes = tuple(codes)
        alphabet = "123A456B789C*0#D"
        values, offsets = [], [0]
        for code in self.codes:
            values.extend(alphabet.find(ch) for ch in code)
            offsets.append(len(values))
        self.values = (ctypes.c_int*len(values))(*values)
        self.offsets = (ctypes.c_size_t*len(offsets))(*offsets)
        self.history = (ctypes.c_int*32)()
        self.length = 0

    def step(self, key, flags):
        native = getattr(_lib, "srb_dtmf_rule_step", None)
        if native is not None:
            if not getattr(native, "_srb_signature_ready", False):
                ip = ctypes.POINTER(ctypes.c_int)
                sp = ctypes.POINTER(ctypes.c_size_t)
                native.argtypes = [ip, sp, ip, sp, ctypes.c_size_t, ctypes.c_int, ctypes.c_int]
                native.restype = ctypes.c_int
                native._srb_signature_ready = True
            length = ctypes.c_size_t(self.length)
            result = native(self.history, ctypes.byref(length), self.values,
                            self.offsets, len(self.codes), key, flags)
            self.length = length.value
            return result
        if flags & 1:
            self.length = 0
        if not flags & 2:
            return -1
        if self.length == 32:
            ctypes.memmove(self.history, ctypes.byref(self.history,ctypes.sizeof(ctypes.c_int)),31*ctypes.sizeof(ctypes.c_int))
            self.length = 31
        self.history[self.length] = key
        self.length += 1
        fn = getattr(_lib,"srb_dtmf_rule_match",None)
        if fn is not None:
            ptr = ctypes.POINTER(ctypes.c_int)
            if not getattr(fn, "_srb_signature_ready", False):
                fn.argtypes = [ptr,ctypes.c_size_t,ptr,ctypes.POINTER(ctypes.c_size_t),ctypes.c_size_t]
                fn.restype = ctypes.c_int
                fn._srb_signature_ready = True
            result = fn(self.history,self.length,self.values,self.offsets,len(self.codes))
        else:
            sequence = "".join("123A456B789C*0#D"[self.history[i]] for i in range(self.length))
            result = next((i for i,code in enumerate(self.codes) if sequence.endswith(code)),-1)
        if result >= 0:
            self.length = 0
        return result


def remote_fade(out,n,last=None):
    # Preserve the older gain-ramp calling convention as well.
    if last is not None and np.isscalar(last):
        return remote_gain_ramp(out,n,last)
    fn = getattr(_lib,"srb_remote_fade",None)
    if (fn is not None and out.ndim==2 and out.shape[1]==2 and 0<=n<=len(out)
            and out.dtype==np.float32 and out.flags.c_contiguous and out.flags.aligned and out.flags.writeable
            and (last is None or (last.shape==(2,) and last.dtype==np.float32 and last.flags.c_contiguous and last.flags.aligned))):
        ptr = _FLOAT_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr,ptr,ctypes.c_size_t,ctypes.c_int]
            fn.restype = None
            fn._srb_signature_ready = True
        fn(out.ctypes.data_as(ptr),None if last is None else last.ctypes.data_as(ptr),n,int(last is None))
        return
    envelope=np.linspace(0 if last is None else 1,1 if last is None else 0,n,dtype=np.float32)[:,None]
    if last is None:
        out[:n]*=envelope
    else:
        out[:n]=envelope*last


def scheduled_dtmf_pcm(frequencies, sample_rate, duration=.25, gap_seconds=.1):
    fn = getattr(_lib, "srb_dtmf_sequence", None)
    if fn is None:
        return None
    tones = np.require(frequencies, dtype=np.float64, requirements=["C", "A"])
    frames, gap = int(sample_rate * duration), int(sample_rate * gap_seconds)
    if tones.ndim != 2 or tones.shape[1] != 2 or not len(tones) or frames <= 0 or gap < 0:
        return None
    z = ctypes.c_size_t
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [_FLOAT_PTR, _DOUBLE_PTR, z, z, z, ctypes.c_double, z]
        fn.restype = None
        fn._srb_signature_ready = True
    block = np.empty(len(tones) * frames + (len(tones) - 1) * gap, dtype=np.float32)
    fn(block.ctypes.data_as(_FLOAT_PTR), tones.ctypes.data_as(_DOUBLE_PTR), len(tones), frames,
       gap, duration, int(sample_rate * .01))
    return pcm16le(block)


def generate_dtmf_native(n,duration,f1,f2,fade):
    fn=getattr(_lib,"srb_generate_dtmf",None)
    if fn is None or n<0 or fade<0:
        return None
    out=np.empty(n,dtype=np.float32)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.POINTER(ctypes.c_float),ctypes.c_size_t]+[ctypes.c_double]*3+[ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(_FLOAT_PTR),n,duration,f1,f2,fade)
    return out


def generate_mf_native(n,rate,f1,f2):
    fn=getattr(_lib,"srb_generate_mf",None)
    if fn is None or n<0 or rate<=0:
        return None
    out=np.empty(n,dtype=np.float32)
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ctypes.POINTER(ctypes.c_float),ctypes.c_size_t]+[ctypes.c_double]*3
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(_FLOAT_PTR),n,rate,f1,f2)
    return out


def opus_headroom(block):
    if not np.size(block):
        return np.array(block, dtype=np.float32, order='C', copy=True)
    if isinstance(block, np.ndarray) and block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned:
        fn64 = getattr(_lib, "srb_opus_headroom_f64", None)
        if fn64 is not None:
            out = np.empty(block.shape, dtype=np.float32)
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_FLOAT_PTR, _DOUBLE_PTR, ctypes.c_size_t]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(out.ctypes.data_as(_FLOAT_PTR), block.ctypes.data_as(_DOUBLE_PTR), block.size)
            return out
    fn=getattr(_lib,"srb_opus_headroom",None)
    if fn is not None:
        src=np.require(block,dtype=np.float32,requirements=["C","A"])
        out=np.empty_like(src)
        ptr = _FLOAT_PTR
        if not getattr(fn, "_srb_signature_ready", False):
            fn.argtypes = [ptr,ptr,ctypes.c_size_t]
            fn.restype = None
            fn._srb_signature_ready = True
        fn(out.ctypes.data_as(ptr),src.ctypes.data_as(ptr),src.size)
        return out
    block=np.nan_to_num(block,nan=0.0,posinf=0.0,neginf=0.0)
    block=block*np.float32(.794328)
    peak=np.max(np.abs(block)) if block.size else 0.0
    if peak>.95:
        block=block*np.float32(.95/peak)
    return np.ascontiguousarray(block,dtype=np.float32)


def interleave_planar(data):
    src=np.asarray(data)
    if src.ndim!=2 or src.shape[0] not in (1,2):
        raise ValueError("Expected mono or stereo planar audio")
    if src.dtype == np.float64 and src.flags.c_contiguous and src.flags.aligned:
        fn64 = getattr(_lib, "srb_interleave_planar_f64", None)
        if fn64 is not None:
            channels, frames = src.shape
            out = np.empty((frames, channels), dtype=np.float32)
            if frames:
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [_FLOAT_PTR, _DOUBLE_PTR, ctypes.c_size_t, ctypes.c_int]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(_FLOAT_PTR), src.ctypes.data_as(_DOUBLE_PTR), frames, channels)
            return out
    fn=getattr(_lib,"srb_interleave_planar",None)
    if fn is None or src.dtype!=np.float32 or not src.flags.c_contiguous or not src.flags.aligned:
        return np.ascontiguousarray(src.T,dtype=np.float32)
    channels,frames=src.shape
    out=np.empty((frames,channels),dtype=np.float32)
    if not frames:
        return out
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ptr,ctypes.c_size_t,ctypes.c_int]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr),src.ctypes.data_as(ptr),frames,channels)
    return out


def scale_envelope(block,gain):
    if (isinstance(gain, np.ndarray) and block.ndim == 2
            and gain.shape == (len(block), 1)
            and all(a.dtype == np.float64 and a.flags.c_contiguous and a.flags.aligned
                    for a in (block, gain))):
        fn64 = getattr(_lib, "srb_scale_envelope_f64", None)
        if fn64 is not None:
            out = np.empty_like(block)
            if block.size:
                ptr = _DOUBLE_PTR
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [ptr, ptr, ptr, ctypes.c_size_t, ctypes.c_size_t]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(ptr), block.ctypes.data_as(ptr),
                     gain.ctypes.data_as(ptr), len(block), block.shape[1])
            return out
    fn=getattr(_lib,"srb_scale_envelope",None)
    if (fn is None or not isinstance(gain, np.ndarray) or not block.size or block.ndim!=2 or block.shape[1]!=2 or gain.shape!=(len(block),1)
            or not all(a.dtype==np.float32 and a.flags.c_contiguous and a.flags.aligned for a in (block,gain))):
        return block*gain
    out=np.empty_like(block)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ptr,ptr,ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr),block.ctypes.data_as(ptr),gain.ctypes.data_as(ptr),len(block))
    return out


def sanitize_clip_inplace(block):
    if not block.size:
        return block
    if block.dtype == np.float64 and block.flags.c_contiguous and block.flags.aligned and block.flags.writeable:
        fn64 = getattr(_lib, "srb_sanitize_clip_f64", None)
        if fn64 is not None:
            if not getattr(fn64, "_srb_signature_ready", False):
                fn64.argtypes = [_DOUBLE_PTR, ctypes.c_size_t]
                fn64.restype = None
                fn64._srb_signature_ready = True
            fn64(block.ctypes.data_as(_DOUBLE_PTR), block.size)
            return block
    fn=getattr(_lib,"srb_sanitize_clip",None)
    if fn is None or block.dtype!=np.float32 or not block.flags.c_contiguous or not block.flags.aligned or not block.flags.writeable:
        np.nan_to_num(block,copy=False,nan=0.0,posinf=1.0,neginf=-1.0)
        return gain_clip_inplace(block,1.0)
    ptr = _FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ctypes.c_size_t]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(block.ctypes.data_as(ptr),block.size)
    return block


def programme_gain(pad, duck, previous, toks):
    """Combine programme gain stages in their original order."""
    if (isinstance(duck, np.ndarray) and duck.dtype == np.float64
            and duck.flags.c_contiguous and duck.flags.aligned
            and all(isinstance(v, (float, np.float64)) for v in (pad, previous, toks))):
        fn64 = getattr(_lib, "srb_programme_gain_f64", None)
        if fn64 is not None:
            out = np.empty_like(duck)
            if duck.size:
                ptr = _DOUBLE_PTR
                if not getattr(fn64, "_srb_signature_ready", False):
                    fn64.argtypes = [ptr, ptr, ctypes.c_size_t, ctypes.c_double, ctypes.c_double, ctypes.c_double]
                    fn64.restype = None
                    fn64._srb_signature_ready = True
                fn64(out.ctypes.data_as(ptr), duck.ctypes.data_as(ptr), duck.size, pad, previous, toks)
            return out
    fn=getattr(_lib,"srb_programme_gain",None)
    if np.isscalar(duck):
        return pad*duck*previous*toks
    if (fn is None or not isinstance(duck, np.ndarray) or duck.dtype!=np.float32 or not duck.flags.c_contiguous
            or not duck.flags.aligned or duck.ndim!=2 or duck.shape[1]!=1):
        return pad*duck*previous*toks
    out=np.empty_like(duck)
    if not duck.size:
        return out
    ptr=_FLOAT_PTR
    if not getattr(fn, "_srb_signature_ready", False):
        fn.argtypes = [ptr,ptr,ctypes.c_size_t,ctypes.c_float,ctypes.c_float,ctypes.c_float]
        fn.restype = None
        fn._srb_signature_ready = True
    fn(out.ctypes.data_as(ptr),duck.ctypes.data_as(ptr),duck.size,pad,previous,toks)
    return out
