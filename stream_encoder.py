import ctypes
import logging
import os
import sys
import json
import base64
import shutil
import socket
import subprocess
import threading
import queue
import uuid
import time
import urllib.request
import urllib.parse
import numpy as np
from native_mixer import EncoderReconnectLoop, NativeEncoderQueue, send_encoded_stream, stop_ffmpeg, encoder_handshake, encode_broadcast_pcm16le, pcm16le, encoder_meter, scale_audio
from PySide6.QtCore import Qt
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QFormLayout, QLineEdit, QComboBox,
    QSpinBox, QSlider, QCheckBox, QPushButton, QListWidget, QGroupBox,
    QDialogButtonBox, QMessageBox
)

if getattr(sys, "frozen", False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()

_ENCODER_DATA_DIR = os.environ.get("SRB_PROFILE_DIR") or os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ServiciosRadioBroadcaster", "encoders")
ENCODERS_JSON_PATH = os.path.join(_ENCODER_DATA_DIR, "encoders_config.json")
_LEGACY_ENCODERS_PATH = os.path.join(_BASE_DIR, "encoders_config.json")


def _resolve_ffmpeg_path() -> str:
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates = [os.path.join(_BASE_DIR, exe_name)]

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, exe_name))

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    found = shutil.which("ffmpeg")
    if found:
        return found

    return "ffmpeg"


def _encode_pcm_block(audio_chunk):
    arr = np.asarray(audio_chunk)
    if not arr.size or arr.ndim not in (1, 2):
        return None
    divisor = np.float32(1.0)
    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        divisor = np.float32(max(abs(info.min), info.max))
    data = arr.astype(np.float32, copy=False)
    native = encode_broadcast_pcm16le(data, divisor)
    if native is not None:
        return native
    if divisor != 1.0:
        data = data / divisor
    if data.ndim == 1:
        data = np.column_stack((data, data))
    elif data.ndim == 2:
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        elif data.shape[1] > 2:
            data = data[:, :2]
    native = pcm16le(data)
    if native is not None:
        return native
    work = np.clip(data, -1.0, 1.0)
    np.nan_to_num(work, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    work *= np.float32(32767.0)
    return work.astype("<i2").tobytes()


class Encoder:
    def __init__(self, name="Nuevo Encoder", server_type="Servidor Integrado",
                 host="127.0.0.1", port=8000, mount="/live",
                 user="source", password="hackme", codec="MP3", bitrate=128,
                 max_listeners=100, http_auth_enabled=False, http_auth_users=None,
                 bind_host="0.0.0.0", enc_id=None, sample_rate=44100,
                 auto_connect=False, processed=True, channels=2, send_metadata=True, volume=100):
        self.id = enc_id or str(uuid.uuid4())
        self.name = name
        self.server_type = server_type
        self.host = host
        self.port = int(port)
        self.mount = mount if str(mount).startswith("/") else f"/{mount}"
        self.user = user
        self.password = password
        self.codec = codec            # "MP3" o "AAC+"
        self.bitrate = int(bitrate)   # 32 a 320 kbps
        self.sample_rate = int(sample_rate)
        self.auto_connect = bool(auto_connect)
        self.processed = bool(processed)
        self.volume = max(0, min(200, int(volume)))
        self.channels = 1 if channels == 1 else 2
        self.send_metadata = bool(send_metadata)
        self.peak_levels = (0.0, 0.0, 0.0, 0)
        self.peak_time = 0.0
        self.decoded_peak_levels = (0.0, 0.0, 0.0, 0)
        self.decoded_peak_time = 0.0
        self._monitor = None

        # Opciones de Servidor Integrado y HTTP Basic Auth por encoder
        self.integrated_server_enabled = (self.server_type == "Servidor Integrado")
        self.integrated_bind_host = bind_host or "0.0.0.0"
        self.integrated_port = self.port
        self.integrated_mount = self.mount
        self.integrated_max_listeners = max(1, int(max_listeners or 1))
        self.http_auth_enabled = bool(http_auth_enabled)
        self.http_auth_users = dict(http_auth_users or {})

        self.is_connected = False
        self.last_error = ""
        self._manual_disconnect = False
        self._socket = None
        self._ffmpeg_proc = None
        self._pcm_queue = None
        self._stop_event = threading.Event()
        self._feeder_thread = None
        self._sender_thread = None
        self._lock = threading.Lock()
        self._op_lock = threading.RLock()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "server_type": self.server_type,
            "host": self.host,
            "port": int(self.port),
            "mount": self.mount,
            "user": self.user,
            "password": self.password,
            "codec": self.codec,
            "bitrate": int(self.bitrate),
            "sample_rate": int(self.sample_rate),
            "auto_connect": bool(self.auto_connect),
            "processed": self.processed,
            "volume": self.volume,
            "channels": self.channels,
            "send_metadata": self.send_metadata,
            "integrated_server_enabled": self.integrated_server_enabled,
            "integrated_bind_host": self.integrated_bind_host,
            "integrated_port": int(self.integrated_port),
            "integrated_mount": self.integrated_mount,
            "integrated_max_listeners": max(1, int(self.integrated_max_listeners)),
            "http_auth_enabled": bool(self.http_auth_enabled),
            "http_auth_users": dict(self.http_auth_users),
        }

    @classmethod
    def from_dict(cls, data: dict):
        return cls(
            enc_id=data.get("id"),
            name=data.get("name", "Nuevo Encoder"),
            server_type=data.get("server_type", "Servidor Integrado"),
            host=data.get("host", "127.0.0.1"),
            port=int(data.get("port", 8000)),
            mount=data.get("mount", "/live"),
            user=data.get("user", "source"),
            password=data.get("password", "hackme"),
            codec=data.get("codec", "MP3"),
            bitrate=int(data.get("bitrate", 128)),
            sample_rate=int(data.get("sample_rate", 44100)),
            auto_connect=bool(data.get("auto_connect", False)),
            processed=bool(data.get("processed", True)),
            volume=data.get("volume", 100),
            channels=data.get("channels", 2),
            send_metadata=data.get("send_metadata", True),
            max_listeners=max(1, int(data.get("integrated_max_listeners", 100))),
            http_auth_enabled=bool(data.get("http_auth_enabled", False)),
            http_auth_users=data.get("http_auth_users", {}),
            bind_host=data.get("integrated_bind_host", "0.0.0.0"),
        )

    def _start_ffmpeg_encoder(self):
        if self.codec == "MP3":
            codec_args = ["-c:a", "libmp3lame", "-b:a", f"{self.bitrate}k", "-f", "mp3"]
        else:
            codec_args = ["-c:a", "aac", "-b:a", f"{self.bitrate}k", "-f", "adts"]

        cmd = [
            _resolve_ffmpeg_path(),
            "-hide_banner",
            "-loglevel", "error",
            "-f", "s16le",
            "-ar", str(self.sample_rate),
            "-ac", "2",
            "-i", "pipe:0",
            "-ac", str(self.channels),
            *codec_args,
            "pipe:1",
        ]

        popen_kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._ffmpeg_proc = subprocess.Popen(cmd, **popen_kwargs)

    def _feeder_loop(self, proc, pending):
        if proc is None or proc.stdin is None:
            return
        try:
            if isinstance(pending, NativeEncoderQueue) and pending.feed_pipe(proc.stdin):
                return
            while not self._stop_event.is_set() and self._ffmpeg_proc is proc:
                try:
                    chunk = pending.get(timeout=0.2)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                view = memoryview(chunk)
                while view and not self._stop_event.is_set() and self._ffmpeg_proc is proc:
                    written = proc.stdin.write(view)
                    if not written:
                        raise BrokenPipeError('FFmpeg PCM pipe closed')
                    view = view[written:]
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            if self._op_lock.acquire(blocking=False):
                try:
                    if not self._stop_event.is_set() and self._ffmpeg_proc is proc:
                        self.last_error = f"Error enviando PCM al codificador: {e}"
                        self.disconnect(manual=False)
                finally:
                    self._op_lock.release()

    def _start_peak_monitor(self):
        try:
            fmt = "mp3" if self.codec == "MP3" else "aac"
            kwargs = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "bufsize": 0}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen([_resolve_ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-f", fmt, "-probesize", "4096", "-analyzeduration", "0", "-i", "pipe:0", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"], **kwargs)
            pending = None
            if sys.platform == "win32":
                try:
                    candidate = NativeEncoderQueue(64)
                    if hasattr(candidate.lib, "srb_encoder_queue_try_push"):
                        pending = candidate
                except (RuntimeError, AttributeError, MemoryError):
                    pass
            if pending is None:
                pending = queue.Queue(maxsize=64)
            monitor = (proc, pending)
            with self._lock:
                self._monitor = monitor

            def feed():
                try:
                    if isinstance(pending, NativeEncoderQueue) and pending.feed_pipe(proc.stdin):
                        return
                    while self._monitor is monitor:
                        try:
                            chunk = pending.get(timeout=0.25)
                        except queue.Empty:
                            continue
                        if chunk is None:
                            break
                        view = memoryview(chunk)
                        while view:
                            n = proc.stdin.write(view)
                            if not n:
                                return
                            view = view[n:]
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    pass
            def read():
                tail = b""
                try:
                    while self._monitor is monitor:
                        chunk = os.read(proc.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        data = tail + chunk if tail else chunk
                        size = len(data) // 4 * 4
                        tail = data[size:]
                        if size:
                            with self._lock:
                                if self._monitor is monitor:
                                    levels = encoder_meter(self.decoded_peak_levels, data[:size], decoded=True)
                                    if levels is not None:
                                        self.decoded_peak_levels = levels
                                        self.decoded_peak_time = time.monotonic()
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    pass
            threading.Thread(target=feed, daemon=True).start()
            threading.Thread(target=read, daemon=True).start()
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            self._stop_peak_monitor()

    def _stop_peak_monitor(self, expected=None):
        with self._lock:
            if expected is not None and self._monitor is not expected:
                return
            monitor, self._monitor = self._monitor, None
        if monitor is not None:
            proc, pending = monitor
            if isinstance(pending, NativeEncoderQueue):
                pending.close()
            def cleanup():
                try:
                    stop_ffmpeg(proc)
                except (OSError, subprocess.TimeoutExpired):
                    logging.getLogger(__name__).exception("Error cerrando el medidor del codificador")
                    if proc.poll() is None:
                        return
                for pipe in (proc.stdin, proc.stdout):
                    try:
                        pipe.close()
                    except Exception:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        pass
            threading.Thread(target=cleanup, daemon=True).start()

    def _sender_loop(self, proc, sock):
        if proc is None or proc.stdout is None:
            return
        try:
            if self._stop_event.is_set() or self._ffmpeg_proc is not proc:
                return

            def monitor_block(encoded=None, address=None, size=0):
                monitor = self._monitor
                if monitor is None or self._ffmpeg_proc is not proc:
                    return
                pending = monitor[1]
                try:
                    if isinstance(pending, NativeEncoderQueue):
                        if encoded is not None:
                            address, size = ctypes.cast(ctypes.c_char_p(encoded), ctypes.c_void_p), len(encoded)
                        pending.push_monitor(address, size)
                    else:
                        pending.put_nowait(encoded if encoded is not None else ctypes.string_at(address, size))
                except (queue.Full, MemoryError):
                    self._stop_peak_monitor(monitor)

            def observe(address, size):
                if self._stop_event.is_set() or self._ffmpeg_proc is not proc:
                    return False
                monitor_block(address=address, size=size)
                return True

            if send_encoded_stream(proc.stdout, sock, observe):
                return
            fd = proc.stdout.fileno()
            while not self._stop_event.is_set() and self._ffmpeg_proc is proc:
                encoded = os.read(fd, 4096)
                if not encoded:
                    raise EOFError("El codificador dejó de producir audio")
                if self._stop_event.is_set() or self._ffmpeg_proc is not proc:
                    break
                sock.sendall(encoded)
                monitor_block(encoded)
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            if self._op_lock.acquire(blocking=False):
                try:
                    if not self._stop_event.is_set() and self._ffmpeg_proc is proc:
                        self.last_error = f"Error enviando stream por red: {e}"
                        self.disconnect(manual=False)
                finally:
                    self._op_lock.release()

    def connect(self, *, automatic=False):
        with self._op_lock:
            if automatic and self._manual_disconnect:
                return False, "Autoconexión cancelada"
            self.disconnect(manual=False)
            self.last_error = ""
            if not automatic:
                self._manual_disconnect = False
            try:
                # Si usa Servidor Integrado, nos aseguramos de levantarlo primero con su configuración
                if self.server_type == "Servidor Integrado":
                    self.host = "127.0.0.1"
                    try:
                        from server import integrated_server
                        integrated_server.ensure_running_for_encoder(self)
                    except Exception:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        pass

                self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self._socket.settimeout(5.0)
                self._socket.connect((self.host, self.port))

                content_type = "audio/mpeg" if self.codec == "MP3" else "audio/aacp"

                if self.server_type in ("Servidor Integrado", "Icecast Externo"):
                    if self.server_type == "Servidor Integrado":
                        auth_str = "source:local"
                    else:
                        auth_str = f"{self.user}:{self.password}"
                    auth_b64 = base64.b64encode(auth_str.encode("utf-8")).decode("utf-8")
                    mount_path = self.mount if str(self.mount).startswith("/") else f"/{self.mount}"
                    headers = (
                        f"SOURCE {mount_path} HTTP/1.0\r\n"
                        f"Authorization: Basic {auth_b64}\r\n"
                        f"User-Agent: RadioBroadcaster/1.0\r\n"
                        f"Content-Type: {content_type}\r\n"
                        f"ice-name: {self.name}\r\n"
                        f"ice-bitrate: {self.bitrate}\r\n"
                        f"ice-audio-info: bitrate={self.bitrate};samplerate={self.sample_rate};channels={self.channels}\r\n"
                        f"ice-public: 1\r\n\r\n"
                    )
                    request = headers.encode("latin1")
                    code = encoder_handshake(self._socket, request)
                    if code is None:
                        self._socket.sendall(request)
                        response = bytearray()
                        while b"\n" not in response and len(response) < 8192:
                            part = self._socket.recv(min(1024, 8192 - len(response)))
                            if not part:
                                break
                            response.extend(part)
                        status = bytes(response).split(b"\n", 1)[0].decode("latin1").strip()
                        fields = status.split()
                        code = int(fields[1]) if (len(fields) >= 2 and fields[0].startswith(("HTTP/", "ICE/"))
                            and len(fields[1]) == 3 and fields[1].isascii() and fields[1].isdigit()) else -1
                    if code < 0:
                        code = None
                    if code != 200:
                        self.disconnect(manual=False)
                        reasons = {
                            400: "Solicitud o formato de emisión no aceptado",
                            401: "Autenticación incorrecta: revisa usuario y contraseña de emisión",
                            403: "Emisión prohibida: revisa permisos, punto de montaje ocupado o límites de fuentes",
                            404: "Ruta o punto de montaje no encontrado",
                            405: "El servidor no admite el método SOURCE",
                            409: "Conflicto en el punto de montaje",
                            415: "Formato de audio no admitido",
                            501: "Método SOURCE no implementado por el servidor",
                            503: "Servidor no disponible o límite de fuentes alcanzado",
                        }
                        reason = reasons.get(code, "Respuesta HTTP no válida o vacía" if code is None else "Solicitud rechazada")
                        self.last_error = f"Servidor rechazó la conexión ({code if code is not None else 'sin código'}): {reason}"
                        logging.getLogger(__name__).error("Conexión %s rechazada: código %s; %s", self.server_type, code, reason)
                        return False, self.last_error
                else:
                    # Shoutcast v1
                    request = f"{self.password}\r\n".encode("latin1")
                    code = encoder_handshake(self._socket, request, shoutcast=True)
                    if code is None:
                        self._socket.sendall(request)
                        response = bytearray()
                        while b"OK2" not in response and b"\n" not in response and len(response) < 8192:
                            part = self._socket.recv(min(1024, 8192 - len(response)))
                            if not part:
                                break
                            response.extend(part)
                        accepted = b"OK2" in response.split(b"\n", 1)[0]
                    else:
                        accepted = code == 200
                    if not accepted:
                        self.disconnect(manual=False)
                        self.last_error = "Contraseña rechazada por servidor Shoutcast"
                        logging.getLogger(__name__).error("Autenticación Shoutcast rechazada")
                        return False, self.last_error

                    icy_headers = (
                        f"icy-name:{self.name}\r\n"
                        f"icy-genre:Various\r\n"
                        f"icy-pub:1\r\n"
                        f"icy-br:{self.bitrate}\r\n"
                        f"content-type:{content_type}\r\n\r\n"
                    )
                    self._socket.sendall(icy_headers.encode("latin1"))

                # Iniciar codificador FFmpeg y los hilos asíncronos
                try:
                    self._start_ffmpeg_encoder()
                except FileNotFoundError:
                    self.disconnect(manual=False)
                    self.last_error = "No se encontró 'ffmpeg' en el sistema para codificar a MP3/AAC+."
                    return False, self.last_error

                self._socket.settimeout(10.0)
                pending = None
                if sys.platform == "win32":
                    try:
                        pending = NativeEncoderQueue(64)
                    except (RuntimeError, AttributeError, MemoryError):
                        pass
                self._pcm_queue = pending if pending is not None else queue.Queue(maxsize=64)
                self._stop_event.clear()

                self.is_connected = True
                if self.send_metadata:
                    encoder_manager.queue_current_metadata()
                self._feeder_thread = threading.Thread(
                    target=self._feeder_loop, args=(self._ffmpeg_proc, self._pcm_queue), daemon=True,
                )
                self._sender_thread = threading.Thread(
                    target=self._sender_loop, args=(self._ffmpeg_proc, self._socket), daemon=True,
                )
                self._feeder_thread.start()
                self._start_peak_monitor()
                self._sender_thread.start()

                return True, f"Encoder '{self.name}' conectado ({self.codec} {self.bitrate} kbps)"
            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                self.disconnect(manual=False)
                self.last_error = str(e)
                logging.getLogger(__name__).error("Fallo de encoder %s: %s (errno=%s)", self.server_type, type(e).__name__, getattr(e, "errno", None))
                return False, str(e)

    def reset_peaks(self):
        self.peak_levels = (0.0, 0.0, 0.0, 0)
        self.decoded_peak_levels = (0.0, 0.0, 0.0, 0)

    def measure_peak(self, block):
        if block is None or not block.size:
            return
        self.peak_levels = encoder_meter(self.peak_levels, block)
        self.peak_time = time.monotonic()

    def send_audio(self, audio_chunk, sample_rate=None):
        if not self.is_connected or self._socket is None or self._stop_event.is_set():
            return
        if audio_chunk is None:
            return
        try:
            if not self.processed:
                audio_chunk = scale_audio(audio_chunk, self.volume / 100.0)
            self.measure_peak(audio_chunk)
            pcm_data = _encode_pcm_block(audio_chunk)
            if pcm_data is not None:
                self.send_pcm(pcm_data)
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            self.last_error = str(e)
            logging.getLogger(__name__).error("Fallo de encoder %s: %s (errno=%s)", self.server_type, type(e).__name__, getattr(e, "errno", None))
            self.disconnect(manual=False)

    def send_pcm(self, pcm_data):
        pending = self._pcm_queue
        if pending is None or not self.is_connected or self._socket is None or self._stop_event.is_set():
            return
        try:
            if isinstance(pending, NativeEncoderQueue):
                pending.push(pcm_data)
                return
            try:
                pending.put_nowait(pcm_data)
            except queue.Full:
                # No bloquear nunca el hilo de audio del automatizador
                try:
                    pending.get_nowait()
                except queue.Empty:
                    pass
                try:
                    pending.put_nowait(pcm_data)
                except queue.Full:
                    pass
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            if self._op_lock.acquire(blocking=False):
                try:
                    if self._pcm_queue is pending and self.is_connected:
                        self.last_error = str(e)
                        self.disconnect(manual=False)
                finally:
                    self._op_lock.release()

    def disconnect(self, manual: bool = True):
        if manual:
            self._manual_disconnect = True
        with self._op_lock:
            if manual:
                self._manual_disconnect = True
            self.is_connected = False
            self._stop_event.set()
            self._stop_peak_monitor()

            pending, self._pcm_queue = self._pcm_queue, None
            if isinstance(pending, NativeEncoderQueue):
                pending.close()
            elif pending is not None:
                # The feeder checks the stop event after taking the next block.
                try:
                    pending.put_nowait(None)
                except queue.Full:
                    pass

            with self._lock:
                sock = self._socket
                self._socket = None
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    pass
                try:
                    sock.close()
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    pass

            proc = self._ffmpeg_proc
            self._ffmpeg_proc = None
            if proc is not None:
                try:
                    stop_ffmpeg(proc, try_terminate=True)
                except (OSError, subprocess.TimeoutExpired):
                    logging.getLogger(__name__).exception("Error cerrando FFmpeg del codificador")
                if proc.poll() is not None:
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            try:
                                pipe.close()
                            except Exception:
                                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                                pass

            cur = threading.current_thread()
            if self._feeder_thread is not None and self._feeder_thread is not cur:
                self._feeder_thread.join(timeout=1.0)
            if self._sender_thread is not None and self._sender_thread is not cur:
                self._sender_thread.join(timeout=1.0)
            self._feeder_thread = None
            self._sender_thread = None


class EncoderManager:
    """Gestiona múltiples encoders simultáneos e indefinidos con persistencia JSON y autoconexión."""
    def __init__(self):
        self.encoders = []
        self.last_music_title = ""
        self._metadata_queue = queue.Queue(maxsize=1)
        threading.Thread(target=self._metadata_loop, daemon=True).start()
        self._auto_lock = threading.Lock()
        self._auto_run = None

        self._save_lock = threading.RLock()
        if not self.load():
            self.encoders.append(Encoder(
                name="Emisión Principal",
                server_type="Servidor Integrado",
                host="127.0.0.1",
                port=8000,
                mount="/live",
                codec="MP3",
                bitrate=128,
                max_listeners=100,
                auto_connect=False,
            ))
            self.save()

    def start_auto_connect(self):
        with self._auto_lock:
            if self._auto_run is not None and self._auto_run[1].is_alive():
                return
            loop = EncoderReconnectLoop()
            worker = threading.Thread(target=loop.run, args=(lambda: self._scan_auto_connect(loop),),
                                      daemon=True, name="EncoderReconnect")
            self._auto_run = (loop, worker)
            worker.start()

    def wake_auto_connect(self):
        with self._auto_lock:
            if self._auto_run is not None:
                self._auto_run[0].signal()

    def stop_auto_connect(self):
        with self._auto_lock:
            running, self._auto_run = self._auto_run, None
            if running is None:
                return
            loop, worker = running
            loop.signal(stop=True)
        if worker is not threading.current_thread():
            worker.join(timeout=1.5)

    def _scan_auto_connect(self, loop):
        for enc in list(self.encoders):
            if loop.stopped():
                return
            if not enc._op_lock.acquire(blocking=False):
                continue
            try:
                if loop.stopped():
                    return
                if enc in self.encoders and enc.auto_connect and not enc.is_connected and not enc._manual_disconnect:
                    ok, message = enc.connect(automatic=True)
                    if not ok and not enc._manual_disconnect:
                        logging.getLogger(__name__).warning("Autoconexión de %s: %s", enc.name, message)
            except Exception as e:
                logging.getLogger(__name__).exception("Error de autoconexión del encoder %s", enc.name)
                enc.last_error = str(e)
            finally:
                enc._op_lock.release()

    def add_encoder(self, enc: Encoder):
        self.encoders.append(enc)
        self.save()
        self.start_auto_connect()
        self.wake_auto_connect()

    def remove_encoder(self, index: int):
        if 0 <= index < len(self.encoders):
            enc = self.encoders[index]
            with enc._op_lock:
                self.encoders.remove(enc)
                enc.disconnect(manual=True)
            try:
                from server import integrated_server
                integrated_server.stop_for_encoder(enc)
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass
            self.save()

    def update_music_metadata(self, title):
        title = str(title).strip()
        if not title or title == self.last_music_title:
            return
        self.last_music_title = title
        self.queue_current_metadata()

    def queue_current_metadata(self):
        title = self.last_music_title
        if not title:
            return
        try:
            self._metadata_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self._metadata_queue.put_nowait(title)
        except queue.Full:
            pass

    def _metadata_loop(self):
        while True:
            title = self._metadata_queue.get()
            for enc in list(self.encoders):
                if not enc.is_connected or not enc.send_metadata:
                    continue
                try:
                    if enc.server_type == "Servidor Integrado":
                        from server import integrated_server
                        integrated_server.update_metadata(enc, title)
                        continue
                    if enc.server_type == "Icecast Externo":
                        query = urllib.parse.urlencode({"mount":enc.mount,"mode":"updinfo","song":title})
                        req = urllib.request.Request(f"http://{enc.host}:{enc.port}/admin/metadata?{query}")
                        auth = base64.b64encode(f"{enc.user}:{enc.password}".encode()).decode()
                        req.add_header("Authorization","Basic "+auth)
                    elif enc.server_type == "Shoutcast v1":
                        query = urllib.parse.urlencode({"pass":enc.password,"mode":"updinfo","song":title})
                        req = urllib.request.Request(f"http://{enc.host}:{enc.port}/admin.cgi?{query}",headers={"User-Agent":"Mozilla/5.0"})
                    else:
                        continue
                    with urllib.request.urlopen(req,timeout=4) as response:
                        response.read(1024)
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    print(f"No se pudieron actualizar los metadatos del encoder {enc.name}")

    def send_audio(self, audio_chunk, dry=None):
        pcm = {}
        for enc in list(self.encoders):
            if enc.is_connected:
                block = audio_chunk if enc.processed or dry is None else dry
                gain = 100 if enc.processed else enc.volume
                key = (id(block), gain)
                if key not in pcm:
                    if gain != 100:
                        block = scale_audio(block, gain / 100.0)
                    pcm[key] = (block, _encode_pcm_block(block))
                scaled, payload = pcm[key]
                enc.measure_peak(scaled)
                if payload is not None:
                    enc.send_pcm(payload)

    def disconnect_all(self):
        for enc in self.encoders:
            enc.disconnect(manual=True)

    def save(self, path: str = ENCODERS_JSON_PATH):
        with self._save_lock:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
                data = [e.to_dict() for e in self.encoders]
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
                return True
            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                print(f"Error guardando encoders_config.json: {e}")
                return False

    def load(self, path: str = ENCODERS_JSON_PATH) -> bool:
        candidates = [path, path + ".preupdate.bak"]
        if not os.environ.get("SRB_PROFILE_DIR") and path == ENCODERS_JSON_PATH:
            candidates += [_LEGACY_ENCODERS_PATH, _LEGACY_ENCODERS_PATH + ".preupdate.bak"]
        for candidate in candidates:
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, list) and all(isinstance(item, dict) for item in raw):
                    self.encoders = [Encoder.from_dict(item) for item in raw]
                    if candidate != path:
                        self.save(path)
                    return True
            except FileNotFoundError:
                continue
            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                print(f"Error cargando encoders_config.json: {e}")
        return False


encoder_manager = EncoderManager()


# -------------------------------------------------------------
# DIÁLOGO DE USUARIO HTTP BASIC AUTH PARA OYENTES
# -------------------------------------------------------------
class _ListenerUserDialog(QDialog):
    def __init__(self, username="", password="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Usuario de Autenticación HTTP")
        self.resize(340, 150)
        layout = QFormLayout(self)

        self.txt_user = QLineEdit(username)
        self.txt_pass = QLineEdit(password)
        self.txt_pass.setEchoMode(QLineEdit.PasswordEchoOnEdit)

        layout.addRow("Usuario:", self.txt_user)
        layout.addRow("Contraseña:", self.txt_pass)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        layout.addRow(btns)

    def _on_accept(self):
        if not self.txt_user.text().strip():
            QMessageBox.warning(self, "Campo Obligatorio", "Introduce un nombre de usuario.")
            return
        self.accept()

    def get_credentials(self):
        return self.txt_user.text().strip(), self.txt_pass.text()


# -------------------------------------------------------------
# DIÁLOGO DE EDICIÓN / ALTA DE ENCODER
# -------------------------------------------------------------
class EncoderEditDialog(QDialog):
    def __init__(self, encoder: Encoder = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Configurar Encoder")
        self.resize(480, 570)
        self.encoder = encoder
        self._http_users = dict(getattr(encoder, "http_auth_users", {}) or {}) if encoder else {}

        layout = QVBoxLayout(self)
        self.form = QFormLayout()

        self.txt_name = QLineEdit(encoder.name if encoder else "Nuevo Encoder")

        self.combo_server = QComboBox()
        self.combo_server.addItems(["Servidor Integrado", "Icecast Externo", "Shoutcast v1"])
        if encoder:
            srv = encoder.server_type
            if srv not in ("Servidor Integrado", "Icecast Externo", "Shoutcast v1"):
                srv = "Icecast Externo" if "icecast" in srv.lower() else ("Shoutcast v1" if "shoutcast" in srv.lower() else "Servidor Integrado")
            self.combo_server.setCurrentText(srv)

        self.txt_host = QLineEdit(encoder.host if encoder else "127.0.0.1")

        self.spin_port = QSpinBox()
        self.spin_port.setRange(1, 65535)
        self.spin_port.setValue(encoder.port if encoder else 8000)

        self.txt_mount = QLineEdit(encoder.mount if encoder else "/live")

        self.txt_user = QLineEdit(encoder.user if encoder else "source")
        self.txt_pass = QLineEdit(encoder.password if encoder else "hackme")
        self.txt_pass.setEchoMode(QLineEdit.PasswordEchoOnEdit)

        self.combo_codec = QComboBox()
        self.combo_codec.addItems(["MP3", "AAC+"])
        if encoder:
            self.combo_codec.setCurrentText(encoder.codec)

        self.combo_bitrate = QComboBox()
        for b in [32, 48, 64, 96, 128, 160, 192, 256, 320]:
            self.combo_bitrate.addItem(f"{b} kbps", b)
        if encoder:
            idx = self.combo_bitrate.findData(encoder.bitrate)
            if idx >= 0:
                self.combo_bitrate.setCurrentIndex(idx)
        else:
            self.combo_bitrate.setCurrentIndex(4)  # 128 kbps

        self.combo_channels = QComboBox()
        self.combo_channels.setAccessibleName("Canales de emisión")
        self.combo_channels.addItem("Estéreo (2 canales)", 2)
        self.combo_channels.addItem("Mono (1 canal)", 1)
        self.combo_channels.setCurrentIndex(1 if getattr(encoder, "channels", 2) == 1 else 0)

        self.chk_auto_connect = QCheckBox("Autoconectar al iniciar el programa y reconectar si se desconecta")
        self.chk_auto_connect.setAccessibleName("Autoconectar encoder al iniciar y reconectar automáticamente")
        self.chk_auto_connect.setChecked(bool(getattr(encoder, "auto_connect", False) if encoder else False))

        self.form.addRow("Nombre del Encoder:", self.txt_name)
        self.form.addRow("Tipo de Servidor:", self.combo_server)
        self.form.addRow("Host / Dirección IP:", self.txt_host)
        self.form.addRow("Puerto:", self.spin_port)
        self.form.addRow("Punto de Montaje (Mount):", self.txt_mount)
        self.form.addRow("Usuario Emisión (Source):", self.txt_user)
        self.form.addRow("Contraseña Emisión:", self.txt_pass)
        self.form.addRow("Códec de Audio:", self.combo_codec)
        self.form.addRow("Bitrate:", self.combo_bitrate)
        self.form.addRow("Canales de emisión:", self.combo_channels)
        self.form.addRow(self.chk_auto_connect)
        self.chk_processed = QCheckBox("Aplicar procesamiento DSP y VST de emisión")
        self.chk_processed.setChecked(getattr(encoder, "processed", True))
        self.form.addRow(self.chk_processed)
        self.encoder_volume = QSlider(Qt.Horizontal)
        self.encoder_volume.setRange(0, 200)
        self.encoder_volume.setValue(getattr(encoder, "volume", 100))
        self.encoder_volume.setAccessibleName("Volumen independiente del encoder, porcentaje")
        self.encoder_volume.setEnabled(not self.chk_processed.isChecked())
        self.chk_processed.toggled.connect(lambda checked: self.encoder_volume.setEnabled(not checked))
        self.form.addRow("Volumen independiente (0 a 200 %):", self.encoder_volume)
        self.chk_metadata = QCheckBox("Enviar metadatos de emisión")
        self.chk_metadata.setAccessibleName("Enviar metadatos de emisión")
        self.chk_metadata.setChecked(getattr(encoder, "send_metadata", True))
        self.form.addRow(self.chk_metadata)

        layout.addLayout(self.form)

        # Grupo exclusivo para Servidor Integrado (límite de oyentes + HTTP Basic Auth)
        self.grp_integrated = QGroupBox("Opciones del Servidor Integrado")
        l_int = QVBoxLayout(self.grp_integrated)

        f_int = QFormLayout()
        max_l = max(1, int(getattr(encoder, "integrated_max_listeners", 100) if encoder else 100))
        self.txt_max_listeners = QLineEdit(str(max_l))
        self.txt_max_listeners.setValidator(QIntValidator(1, 100000, self))
        self.txt_max_listeners.setPlaceholderText("Mínimo 1")
        self.txt_max_listeners.setAccessibleName("Cantidad máxima de oyentes permitidos (mínimo 1)")
        f_int.addRow("Máximo de oyentes permitidos (mín. 1):", self.txt_max_listeners)
        l_int.addLayout(f_int)

        self.chk_http_auth = QCheckBox("Exigir Autenticación Básica HTTP (usuario y contraseña) a los oyentes")
        self.chk_http_auth.setChecked(bool(getattr(encoder, "http_auth_enabled", False) if encoder else False))
        l_int.addWidget(self.chk_http_auth)

        self.list_http_users = QListWidget()
        l_int.addWidget(self.list_http_users)

        hb_users = QHBoxLayout()
        btn_add_u = QPushButton("Añadir Usuario...")
        btn_edit_u = QPushButton("Editar...")
        btn_del_u = QPushButton("Eliminar")
        btn_add_u.clicked.connect(self._add_http_user)
        btn_edit_u.clicked.connect(self._edit_http_user)
        btn_del_u.clicked.connect(self._del_http_user)
        hb_users.addWidget(btn_add_u)
        hb_users.addWidget(btn_edit_u)
        hb_users.addWidget(btn_del_u)
        l_int.addLayout(hb_users)

        self._tls_drafts = {}
        ssl_button = QPushButton("Configurar SSL / TLS (HTTPS)...")
        ssl_button.clicked.connect(self._edit_tls)
        l_int.addWidget(ssl_button)
        layout.addWidget(self.grp_integrated)
        self._refresh_http_users()

        btn_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        btn_box.accepted.connect(self._validate_and_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

        self.combo_server.currentTextChanged.connect(self._update_fields_visibility)
        self._update_fields_visibility(self.combo_server.currentText())

    def _edit_tls(self):
        from server import IntegratedServerDialog, integrated_server
        port = self.spin_port.value()
        draft = self._tls_drafts.setdefault(port, dict(integrated_server.tls_configs.get(str(port), {})))
        dialog = IntegratedServerDialog(encoder_manager, self)
        dialog._timer.stop()
        dialog._configure_tls(encoder_port=port, draft=draft)

    def _set_row_visible(self, widget, visible: bool):
        if hasattr(self.form, "setRowVisible"):
            self.form.setRowVisible(widget, visible)
        else:
            widget.setVisible(visible)
            lbl = self.form.labelForField(widget)
            if lbl:
                lbl.setVisible(visible)

    def _update_fields_visibility(self, server_type: str):
        is_integrated = (server_type == "Servidor Integrado")
        is_icecast_ext = (server_type == "Icecast Externo")
        is_shoutcast = (server_type == "Shoutcast v1")

        # En Servidor Integrado no se pide Host ni Usuario Source ni Contraseña Source
        self._set_row_visible(self.txt_host, not is_integrated)
        self._set_row_visible(self.txt_mount, is_integrated or is_icecast_ext)
        self._set_row_visible(self.txt_user, is_icecast_ext)
        self._set_row_visible(self.txt_pass, is_icecast_ext or is_shoutcast)

        self.grp_integrated.setVisible(is_integrated)

    def _refresh_http_users(self):
        self.list_http_users.clear()
        for u in sorted(self._http_users.keys()):
            masked = "*" * max(4, len(self._http_users[u]))
            self.list_http_users.addItem(f"{u}  (contraseña: {masked})")

    def _selected_http_user(self):
        row = self.list_http_users.currentRow()
        users = sorted(self._http_users.keys())
        if 0 <= row < len(users):
            return users[row]
        return None

    def _add_http_user(self):
        dlg = _ListenerUserDialog(parent=self)
        if dlg.exec() == QDialog.Accepted:
            u, p = dlg.get_credentials()
            self._http_users[u] = p
            self._refresh_http_users()

    def _edit_http_user(self):
        u_old = self._selected_http_user()
        if not u_old:
            return
        dlg = _ListenerUserDialog(u_old, self._http_users.get(u_old, ""), parent=self)
        if dlg.exec() == QDialog.Accepted:
            u_new, p_new = dlg.get_credentials()
            if u_new != u_old:
                self._http_users.pop(u_old, None)
            self._http_users[u_new] = p_new
            self._refresh_http_users()

    def _del_http_user(self):
        u = self._selected_http_user()
        if u:
            self._http_users.pop(u, None)
            self._refresh_http_users()

    def _validate_and_accept(self):
        if not self.txt_name.text().strip():
            QMessageBox.warning(self, "Campo Obligatorio", "Ingresa un nombre para el encoder.")
            return

        srv = self.combo_server.currentText()
        if srv != "Servidor Integrado" and not self.txt_host.text().strip():
            QMessageBox.warning(self, "Campo Obligatorio", "Ingresa la dirección o IP del servidor.")
            return

        if srv == "Servidor Integrado":
            try:
                max_l = int(self.txt_max_listeners.text().strip())
            except ValueError:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                max_l = 0
            if max_l < 1:
                QMessageBox.warning(
                    self,
                    "Valor inválido",
                    "La cantidad máxima de oyentes debe ser un número igual o mayor a 1."
                )
                self.txt_max_listeners.setFocus()
                self.txt_max_listeners.selectAll()
                return

        self.accept()

    def apply_to_encoder(self, enc: Encoder):
        with enc._op_lock:
            self._apply_encoder_settings(enc)

    def _apply_encoder_settings(self, enc: Encoder):
        previous = enc.to_dict()
        was_connected = enc.is_connected
        enc._manual_disconnect = True
        enc.name = self.txt_name.text().strip()
        enc.server_type = self.combo_server.currentText()
        is_integrated = (enc.server_type == "Servidor Integrado")

        enc.host = "127.0.0.1" if is_integrated else self.txt_host.text().strip()
        enc.port = self.spin_port.value()
        mount_val = self.txt_mount.text().strip() or "/live"
        enc.mount = mount_val if mount_val.startswith("/") else f"/{mount_val}"

        if is_integrated:
            enc.user = "source"
            enc.password = ""
            enc.integrated_server_enabled = True
            enc.integrated_port = enc.port
            enc.integrated_mount = enc.mount
            enc.integrated_max_listeners = max(1, int(self.txt_max_listeners.text().strip() or "1"))
            enc.http_auth_enabled = self.chk_http_auth.isChecked()
            enc.http_auth_users = dict(self._http_users)
        else:
            enc.user = self.txt_user.text().strip()
            enc.password = self.txt_pass.text().strip()
            enc.integrated_server_enabled = False

        enc.codec = self.combo_codec.currentText()
        enc.bitrate = self.combo_bitrate.currentData()
        enc.channels = self.combo_channels.currentData()
        enc.auto_connect = self.chk_auto_connect.isChecked()
        enc.processed = self.chk_processed.isChecked()
        enc.volume = self.encoder_volume.value()
        enc.send_metadata = self.chk_metadata.isChecked()
        if was_connected and previous != enc.to_dict():
            enc.disconnect(manual=False)

        encoder_manager.save()

        # Sincronizar inmediatamente con el servidor integrado (levantar o detener según el tipo)
        try:
            from server import integrated_server
            if is_integrated:
                cfg = self._tls_drafts.get(enc.port)
                if cfg:
                    srv = integrated_server._port_servers.get(enc.port)
                    if srv and srv.is_running:
                        if cfg.get("enabled"):
                            srv.start_tls(cfg)
                        else:
                            srv.stop_tls()
                    integrated_server.tls_configs[str(enc.port)] = cfg
                    integrated_server.save_config()
                integrated_server.apply_config_to_encoder(enc, {
                    "enabled": True,
                    "bind_host": getattr(enc, "integrated_bind_host", "0.0.0.0"),
                    "port": enc.port,
                    "mount": enc.mount,
                    "max_listeners": enc.integrated_max_listeners,
                    "http_auth_enabled": enc.http_auth_enabled,
                    "http_auth_users": enc.http_auth_users,
                })
            else:
                integrated_server.stop_for_encoder(enc)
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        finally:
            enc._manual_disconnect = not enc.auto_connect
            encoder_manager.start_auto_connect()
            encoder_manager.wake_auto_connect()