import logging
import sys
from PySide6.QtGui import QKeySequence
import time
import os
import random
import threading
import logging
import sys
import subprocess
import shutil


def _enter_audio_mmcss():
    if sys.platform != 'win32':
        return None
    try:
        import ctypes as c
        from ctypes import wintypes as w
        avrt = c.WinDLL('avrt', use_last_error=True)
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [w.LPCWSTR, c.POINTER(w.DWORD)]
        avrt.AvSetMmThreadCharacteristicsW.restype = w.HANDLE
        avrt.AvRevertMmThreadCharacteristics.argtypes = [w.HANDLE]
        avrt.AvRevertMmThreadCharacteristics.restype = w.BOOL
        index = w.DWORD()
        handle = avrt.AvSetMmThreadCharacteristicsW('Audio', c.byref(index))
        return (avrt, handle) if handle else None
    except Exception:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        return None

import numpy as np
from native_mixer import peak_level, audible_window, resample_track_into, resample_track_window, process_deck_audio, virtual_tone, decode_pcm16le, NativeBlockingOutput, NativeTrackReader, NativeHipTrack, DeckTimeline, stop_ffmpeg
import media_probe_native
import sounddevice as sd

def _shared_audio_settings(device, kind):
    import sys
    if sys.platform != "win32":
        return None
    info = sd.query_devices(device, kind)
    host = sd.query_hostapis(info["hostapi"])["name"]
    return sd.WasapiSettings(exclusive=False, auto_convert=True) if "WASAPI" in host.upper() else None
import soundfile as sf

from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem, QAbstractItemView
from PySide6.QtCore import Qt, QObject, Signal, QTimer

try:
    from accessibility_manager import accessibility
except ImportError:
    accessibility = None


RANDOM_PREFIX = "[ALEATORIA]"
AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".alac", ".aiff", ".aif", ".wma", ".opus")


def resample_stereo(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Re-muestreo lineal rápido y seguro para bloques estéreo float32."""
    if audio is None or len(audio) == 0 or src_sr == dst_sr or src_sr <= 0 or dst_sr <= 0:
        return audio
    num_samples = max(1, int(round(len(audio) * float(dst_sr) / float(src_sr))))
    if num_samples == len(audio):
        return audio
    out = np.empty((num_samples, audio.shape[1]), dtype=np.float32)
    if len(audio) == 1:
        out[:] = audio[0]
        return out
    # Limit temporary interpolation arrays even for multi-hour recordings.
    scale = (len(audio) - 1) / max(1, num_samples - 1)
    if resample_track_into(out, audio, scale):
        return out
    for start in range(0, num_samples, 65536):
        end = min(start + 65536, num_samples)
        positions = np.arange(start, end, dtype=np.float64) * scale
        left = np.minimum(positions.astype(np.int64), len(audio) - 1)
        right = np.minimum(left + 1, len(audio) - 1)
        fraction = (positions - left).astype(np.float32)[:, None]
        out[start:end] = audio[left] + (audio[right] - audio[left]) * fraction
    return out


def ensure_stereo_float32(audio_data) -> np.ndarray:
    """Garantiza array contiguo float32 con forma (N, 2)."""
    data = np.ascontiguousarray(audio_data, dtype=np.float32)
    if data.ndim == 1:
        data = np.column_stack((data, data))
    elif data.ndim == 2 and data.shape[1] == 1:
        data = np.column_stack((data[:, 0], data[:, 0]))
    elif data.ndim == 2 and data.shape[1] > 2:
        data = np.ascontiguousarray(data[:, :2], dtype=np.float32)
    return data


class _StreamingResampler:
    """Sequential bounded-memory interpolation over a trimmed SoundFile."""
    def __init__(self, source, first, last, target_rate):
        self.source = source
        self.first = first
        self.frames = last - first
        self.total = max(1, round(self.frames * target_rate / source.samplerate))
        self.scale = (self.frames - 1) / max(1, self.total - 1)
        self.start = 0
        self.cache = np.empty((0, 2), dtype=np.float32)

    def read(self, pos, count):
        if count <= 0:
            return np.empty((0, 2), dtype=np.float32)
        last_source_frame = self.frames - 1
        lo = min(int(pos * self.scale), last_source_frame)
        hi = min(int((pos + count - 1) * self.scale) + 1, last_source_frame) + 1
        if lo < self.start or hi > self.start + len(self.cache):
            self.source.seek(self.first + lo)
            self.cache = ensure_stereo_float32(self.source.read(min(self.frames - lo, max(16384, hi - lo)), dtype="float32", always_2d=True))
            self.start = lo
        if hi > self.start + len(self.cache):
            raise RuntimeError("Lectura incompleta durante el remuestreo")
        native = resample_track_window(self.cache, pos, count, self.scale, self.start, self.frames)
        if native is not None:
            return native
        positions = np.arange(pos, pos + count, dtype=np.float64) * self.scale
        left = np.minimum(positions.astype(np.int64), last_source_frame)
        right = np.minimum(left + 1, last_source_frame)
        a = self.cache[left - self.start]
        b = self.cache[right - self.start]
        fraction = (positions - left).astype(np.float32)[:, None]
        return a + (b - a) * fraction


def is_random_track_entry(track_path: str) -> bool:
    """Determina si una entrada corresponde a pista aleatoria (.rot o carpeta aleatoria)."""
    if not track_path:
        return False
    if track_path.lower().startswith(("http://", "https://", "ftp://", "ftps://")):
        from urllib.parse import urlsplit, unquote
        try:
            parsed = urlsplit(track_path)
            return unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1]) or parsed.hostname or "Archivo remoto"
        except ValueError:
            return "Archivo remoto"
    if track_path.startswith(RANDOM_PREFIX):
        return True
    if track_path.lower().endswith(".rot"):
        return True
    if os.path.isdir(track_path):
        return True
    return False


def store_remote_credentials(url):
    from urllib.parse import urlsplit, urlunsplit, unquote
    import hashlib
    parsed = urlsplit(url)
    if parsed.username is None:
        return url
    import keyring
    host = parsed.netloc.rsplit("@", 1)[-1]
    clean = urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))
    account = hashlib.sha256(clean.encode("utf-8")).hexdigest()
    import json
    keyring.set_password("Servicios Radio Broadcaster", account,
                         json.dumps([unquote(parsed.username), unquote(parsed.password or "")]))
    return clean


def resolve_remote_credentials(url):
    from urllib.parse import urlsplit, urlunsplit, quote
    import hashlib
    import json
    parsed = urlsplit(url)
    if parsed.username is not None:
        return url
    try:
        import keyring
        secret = keyring.get_password("Servicios Radio Broadcaster",
                                     hashlib.sha256(url.encode("utf-8")).hexdigest())
    except Exception:
        return url
    if not secret:
        return url
    user, password = json.loads(secret)
    netloc = quote(user, safe="") + ":" + quote(password, safe="") + "@" + parsed.netloc
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def format_track_display(track_path: str) -> str:
    """Devuelve solo el nombre del archivo o carpeta (sin ruta) o estado limpio."""
    if not track_path or track_path == "Detenido":
        return "Detenido"
    if track_path.startswith(RANDOM_PREFIX):
        folder = track_path[len(RANDOM_PREFIX):].strip()
        folder_name = os.path.basename(os.path.normpath(folder)) or folder
        return folder_name
    if track_path.startswith("[") and track_path.endswith("]"):
        return track_path
    return os.path.basename(os.path.normpath(track_path)) or track_path


def format_duration(seconds: float) -> str:
    if seconds is None or seconds <= 0:
        return "00:00"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


_preload_lock = threading.Lock()
_preload_cache = None
_preload_busy = False
_preload_generation = 0


def _expire_preload(generation):
    global _preload_cache
    with _preload_lock:
        if generation == _preload_generation:
            _preload_cache = None


def preload_audio_file(path, max_mb=16):
    max_bytes = max(1, int(max_mb)) * 1024 * 1024
    global _preload_busy, _preload_cache, _preload_generation
    try:
        stat = os.stat(path)
        key = (os.path.abspath(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        return
    with _preload_lock:
        if _preload_cache and (_preload_cache[0] != key or _preload_cache[1].nbytes > max_bytes):
            _preload_cache = None
            _preload_generation += 1
        if _preload_busy or _preload_cache:
            return
        _preload_busy = True
    def worker():
        global _preload_busy, _preload_cache, _preload_generation
        try:
            if stat.st_size > min(20 * 1024 * 1024, max_bytes):
                return
            with sf.SoundFile(path) as source:
                if source.frames * source.channels * 4 > max_bytes:
                    return
                data = source.read(min(source.frames, max_bytes // (4 * source.channels)), dtype='float32')
                rate = source.samplerate
            if data.nbytes <= max_bytes:
                with _preload_lock:
                    _preload_cache = (key, data, rate)
                    _preload_generation += 1
                    generation = _preload_generation
                # Retain the bounded single-file cache until consumed or replaced.
        except Exception:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            pass
        finally:
            with _preload_lock:
                _preload_busy = False
    threading.Thread(target=worker, daemon=True).start()


def find_ffmpeg():
    roots = (getattr(sys, "_MEIPASS", ""), os.path.dirname(os.path.abspath(__file__)),
             os.path.dirname(sys.executable),
             os.path.join(os.path.dirname(sys.executable), "..", "Frameworks"),
             os.path.join(os.path.dirname(sys.executable), "..", "Resources"))
    for root in roots:
        if root:
            for name in ("ffmpeg", "ffmpeg.exe"):
                for folder in (root, os.path.join(root, "bin")):
                    candidate = os.path.abspath(os.path.join(folder, name))
                    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                        return candidate
    return shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")


def virtual_spec(path):
    import json
    if path.startswith("[SILENCIO: ") and path.endswith("]"):
        duration = int(path[11:-1])
        if not 1 <= duration <= 86400:
            raise ValueError("Silencio inválido")
        return {"kind":"silence","duration":duration,"zero":True}
    if not path.startswith("[SRB-TONE:") or not path.endswith("]"):
        return None
    spec = json.loads(path[10:-1])
    kind = spec["kind"]
    duration, pause, volume = (float(spec[k]) for k in ("duration","pause","volume"))
    if kind not in ("MF","DTMF") or not .001 <= duration <= 60 or not 0 <= pause <= 60 or not 0 <= volume <= 100:
        raise ValueError("Tono inválido")
    seq = str(spec["sequence"]).upper()
    keys = seq.split(";") if kind == "MF" else list(seq)
    if not keys or len(keys)>128:
        raise ValueError("Secuencia inválida")
    if kind == "MF":
        freqs = [(float(k.strip().replace(",",".")),) for k in keys]
        if any(not 5 <= f[0] <= 100 for f in freqs):
            raise ValueError("Frecuencia inválida")
    else:
        grid = ("123A","456B","789C","*0#D")
        mapping = {k:(r,c) for r,row in zip((697,770,852,941),grid) for c,k in zip((1209,1336,1477,1633),row)}
        freqs = [mapping[k] for k in keys]
    return dict(spec, duration=duration, pause=pause, volume=volume, freqs=freqs)


class VirtualAudio:
    def __init__(self, spec, rate):
        self.spec, self.rate = spec, rate
        self.tone = round(spec["duration"]*rate)
        self.pause = round(spec.get("pause",0)*rate)
        self.freqs = spec.get("freqs",[])
        self.total = self.tone if not self.freqs else len(self.freqs)*self.tone+(len(self.freqs)-1)*self.pause

    def read(self, pos, count):
        count = min(count,self.total-pos)
        ramp = 0 if self.spec.get("zero",True) else max(1,min(self.tone//2,round(self.rate*.01)))
        native = virtual_tone(pos, count, self.tone, self.pause, self.freqs,
                              self.rate, self.spec.get("volume", 0), ramp)
        if native is not None:
            return native
        out = np.zeros(count,dtype=np.float32)
        if self.freqs:
            idx = np.arange(pos,pos+count)
            segment, offset = np.divmod(idx,self.tone+self.pause)
            for k in np.unique(segment):
                mask = (segment==k)&(offset<self.tone)
                t = offset[mask]/self.rate
                freqs = self.freqs[k]
                values = sum(np.sin(2*np.pi*f*t) for f in freqs)/len(freqs)
                if not self.spec.get("zero",True):
                    n = max(1,min(self.tone//2,round(self.rate*.01)))
                    values *= np.clip(np.minimum(offset[mask],self.tone-1-offset[mask])/n,0,1)
                out[mask] = values*self.spec["volume"]/100
        return np.repeat(out[:,None],2,axis=1)


def read_audio_file(file_path):
    """Use cached audio, libsndfile, then optional LAME HIP."""
    spec = virtual_spec(file_path)
    if spec is not None:
        source = VirtualAudio(spec, 44100)
        if source.total > 44100*300:
            raise ValueError("Use reproducción por bloques para pistas virtuales largas")
        return source.read(0,source.total),44100
    if file_path.lower().startswith(("http://", "https://", "ftp://", "ftps://")):
        exe = find_ffmpeg()
        if not exe:
            raise RuntimeError("FFmpeg no disponible para archivos remotos")
        try:
            result = subprocess.run([exe, "-nostdin", "-v", "error", "-rw_timeout", "15000000",
                                     "-i", resolve_remote_credentials(file_path), "-vn", "-ac", "2", "-ar", "44100",
                                     "-f", "f32le", "pipe:1"],
                                    capture_output=True, check=True, timeout=120,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (subprocess.SubprocessError, OSError):
            raise RuntimeError("No se pudo descargar o decodificar el archivo remoto") from None
        data = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, 2)
        if not len(data):
            raise RuntimeError("Archivo remoto sin audio")
        return data, 44100
    global _preload_cache
    try:
        key = (os.path.abspath(file_path), os.stat(file_path).st_mtime_ns, os.path.getsize(file_path))
        with _preload_lock:
            if _preload_cache and _preload_cache[0] == key:
                _, data, rate = _preload_cache
                _preload_cache = None
                return data, rate
    except OSError:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        pass
    try:
        return sf.read(file_path, dtype='float32')
    except Exception as original:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        if not os.path.isfile(file_path):
            raise
        errors = [str(original)]
        if file_path.lower().endswith(".mp3"):
            try:
                return _decode_mp3_lame(file_path)
            except Exception as fallback:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                errors.append(str(fallback))
        try:
            exe = find_ffmpeg()
            if not exe:
                raise RuntimeError("FFmpeg no disponible")
            result = subprocess.run([exe, "-nostdin", "-v", "error", "-i", file_path,
                                     "-vn", "-ac", "2", "-ar", "44100", "-f", "f32le", "pipe:1"],
                                    capture_output=True, check=True, timeout=120,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            data = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, 2)
            if not len(data):
                raise RuntimeError("Archivo sin audio")
            return data, 44100
        except Exception as fallback:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            raise RuntimeError("; ".join(errors + [str(fallback)])) from fallback


def _decode_mp3_lame(file_path):
    import ctypes as c
    import ctypes.util
    import sys

    class MP3Data(c.Structure):
        _fields_ = [(name, c.c_int) for name in
                    ("header_parsed", "stereo", "samplerate", "bitrate",
                     "mode", "mode_ext", "framesize")] + [
                    ("nsamp", c.c_ulong), ("totalframes", c.c_int),
                    ("framenum", c.c_int)]

    names = ("libmp3lame.dll", "lame_enc.dll", "libmp3lame-0.dll",
             "libmp3lame.so.0", "libmp3lame.dylib")
    roots = (os.path.dirname(os.path.abspath(__file__)),
             getattr(sys, "_MEIPASS", ""), os.path.dirname(sys.executable))
    candidates = [os.path.join(root, name) for root in roots if root
                  for name in names if os.path.isfile(os.path.join(root, name))]
    system_lib = ctypes.util.find_library("mp3lame")
    if system_lib:
        candidates.append(system_lib)
    lib = None
    for candidate in candidates:
        try:
            trial = c.CDLL(candidate)
            trial.hip_decode_init
            trial.hip_decode1_headers
            trial.hip_decode_exit
            lib = trial
            break
        except (OSError, AttributeError):
            continue
    if lib is None:
        raise RuntimeError("No se encuentra una biblioteca LAME con HIP compatible")
    native = NativeHipTrack.open(lib)
    if native is not None:
        with open(file_path, "rb") as source:
            return native.decode(source)
    lib.hip_decode_init.argtypes = []
    lib.hip_decode_init.restype = c.c_void_p
    lib.hip_decode_exit.argtypes = [c.c_void_p]
    lib.hip_decode_exit.restype = c.c_int
    lib.hip_decode1_headers.argtypes = [
        c.c_void_p, c.POINTER(c.c_ubyte), c.c_size_t,
        c.POINTER(c.c_short), c.POINTER(c.c_short), c.POINTER(MP3Data)]
    lib.hip_decode1_headers.restype = c.c_int
    hip = lib.hip_decode_init()
    if not hip:
        raise RuntimeError("No se pudo inicializar HIP")
    left = (c.c_short * 1152)()
    right = (c.c_short * 1152)()
    info = MP3Data()
    blocks = []
    rate = 0
    channels = 0
    try:
        def feed(raw):
            nonlocal rate, channels
            buf = (c.c_ubyte * max(1, len(raw)))()
            if raw:
                c.memmove(buf, raw, len(raw))
            size = len(raw)
            while True:
                n = lib.hip_decode1_headers(hip, buf, size, left, right, c.byref(info))
                size = 0
                if n < 0 or n > 1152:
                    raise RuntimeError("Error de decodificación HIP")
                if n == 0:
                    break
                if info.samplerate <= 0 or info.stereo not in (1, 2):
                    raise RuntimeError("Cabecera MP3 no válida")
                if rate and (rate != info.samplerate or channels != info.stereo):
                    raise RuntimeError("El MP3 cambia de formato durante la reproducción")
                rate, channels = info.samplerate, info.stereo
                block = np.empty((n, 2), dtype=np.float32)
                left_pcm = decode_pcm16le(np.ctypeslib.as_array(left)[:n].astype("<i2", copy=False))
                block[:, 0] = left_pcm
                block[:, 1] = (decode_pcm16le(np.ctypeslib.as_array(right)[:n].astype("<i2", copy=False))
                               if channels == 2 else left_pcm)
                blocks.append(block)

        with open(file_path, "rb") as source:
            header = source.read(10)
            if len(header) == 10 and header[:3] == b"ID3" and all(x < 128 for x in header[6:10]):
                tag_size = 0
                for byte in header[6:10]:
                    tag_size = (tag_size << 7) | byte
                source.seek(10 + tag_size + (10 if header[3] == 4 and header[5] & 16 else 0))
            else:
                source.seek(0)
            while True:
                raw = source.read(4096)
                if not raw:
                    break
                feed(raw)
            feed(b"")
        if not blocks or not rate:
            raise RuntimeError("LAME no obtuvo muestras de audio")
        return np.concatenate(blocks, axis=0), rate
    finally:
        lib.hip_decode_exit(hip)


def get_audio_duration_seconds(file_path: str) -> float:
    spec = virtual_spec(file_path or "")
    if spec is not None:
        return VirtualAudio(spec, 44100).total/44100
    if not file_path or file_path.startswith("[") or file_path.lower().endswith(".rot"):
        return 0.0
    if not os.path.isfile(file_path):
        return 0.0
    fast = media_probe_native.duration(file_path)
    if fast is not None:
        return fast
    try:
        info = sf.info(file_path)
        if info and info.samplerate > 0:
            value = float(info.frames) / float(info.samplerate)
            media_probe_native.remember(file_path, value)
            return value
    except Exception:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        pass
    return 0.0


def pick_random_audio_from_folder(folder_path: str):
    if not folder_path or not os.path.isdir(folder_path):
        return None
    try:
        # Listado en cache (nativo si está): evita un stat por archivo en cada refresco.
        listed = media_probe_native.audio_files(folder_path, AUDIO_EXTENSIONS)
        if listed:
            for _ in range(3):
                choice = random.choice(listed)
                if os.path.isfile(choice):
                    return choice
            media_probe_native.invalidate_folder(folder_path)
        candidates = [
            os.path.join(folder_path, name)
            for name in os.listdir(folder_path)
            if name.lower().endswith(AUDIO_EXTENSIONS)
            and os.path.isfile(os.path.join(folder_path, name))
        ]
        if not candidates:
            return None
        return random.choice(candidates)
    except Exception:
        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
        return None


class DeckSignalBridge(QObject):
    track_finished = Signal(int, int)
    transition_ready = Signal(int, int)


class AudioPlayerDeck:
    """Motor de reproducción independiente por canal (Principal, Sintonías, Auxiliar)."""

    def __init__(self, name: str, deck_num: int = 1, signal_bridge: DeckSignalBridge = None):
        self.name = name
        self.deck_num = deck_num
        self.source_id = f"deck_{deck_num}_{name}"
        self.current_track = "Detenido"
        self.is_playing = False
        self.stop_requested = threading.Event()
        self._stream_lock = threading.Lock()
        self._stream = None
        self._timeline = None
        self._play_token = 0
        self.signal_bridge = signal_bridge
        self.position_seconds = 0.0
        self.duration_seconds = 0.0
        self.fade_parameters = (0.0, 0.0, 0.0)

    def _stop_locked(self):
        self.stop_requested.set()
        if self._timeline is not None:
            self._timeline.stop()
        self.is_playing = False
        self.current_track = "Detenido"
        self._play_token += 1
        if self._stream is not None:
            try:
                self._stream.abort()
            except Exception:
                logging.getLogger(__name__).exception("Error deteniendo la salida de audio")

    def stop(self):
        with self._stream_lock:
            self._stop_locked()

    def play_track(
        self,
        file_path: str,
        device_id: int,
        volume_pct: int = 100,
        engine=None,
        use_dsp: bool = False,
        send_to_broadcast: bool = True,
        config=None,
        fade_in=0.0, fade_out=0.0, overlap=0.0, trim_silence=False, silence_db=-50.0, on_started=None, on_error=None, fade_curve="linear"
    ):
        stop_requested = threading.Event()
        with self._stream_lock:
            self._stop_locked()
            if engine and engine.master_bus and send_to_broadcast:
                engine.master_bus.clear_source(self.source_id)
            self.stop_requested = stop_requested
            self.volume_pct = volume_pct
            self.fade_parameters = (float(fade_in), float(fade_out), float(overlap))
            self.fade_curve = fade_curve
            self.is_playing = True
            self.current_track = file_path
            self.position_seconds = 0.0
            self.duration_seconds = 0.0
            my_token = self._play_token

        def _run():
            local_stream = None
            file_stream = None
            stream_resampler = None
            track_reader = None
            timeline = None
            completed_normally = False
            mmcss = None
            underflows = 0
            remote_temp = None
            try:
                target_dev = device_id if (device_id is not None and device_id >= 0) else None

                if device_id == -2 and engine and engine.master_bus:
                    native_sr = engine.master_bus.sample_rate
                    max_ch = 2
                else:
                    try:
                        dev_info = sd.query_devices(target_dev, 'output')
                        native_sr = int(dev_info.get('default_samplerate', 44100))
                        max_ch = int(dev_info.get('max_output_channels', 2))
                    except Exception:
                        logging.getLogger(__name__).exception("Error consultando dispositivo de salida")
                        native_sr = 44100
                        max_ch = 2

                # Decode remote files to a temporary seekable WAV, not a RAM buffer.
                if file_path.lower().startswith(("http://", "https://", "ftp://", "ftps://")):
                    import tempfile
                    remote_temp = tempfile.TemporaryDirectory(prefix="srb-audio-")
                    local_path = os.path.join(remote_temp.name, "audio.wav")
                    exe = find_ffmpeg()
                    if not exe:
                        raise RuntimeError("FFmpeg no disponible")
                    proc = subprocess.Popen([exe, "-nostdin", "-v", "error", "-rw_timeout", "15000000",
                                             "-i", resolve_remote_credentials(file_path), "-vn", "-ac", "2", "-ar", str(native_sr),
                                             "-c:a", "pcm_f32le", "-y", local_path],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    try:
                        while proc.poll() is None:
                            if my_token != self._play_token or stop_requested.wait(0.1):
                                return
                        if proc.returncode:
                            raise RuntimeError("No se pudo descargar o decodificar el archivo remoto")
                    finally:
                        stop_ffmpeg(proc)
                else:
                    local_path = file_path
                # Stream native-rate long files without allocating the complete recording.
                total_frames = 0
                spec = virtual_spec(file_path)
                virtual = VirtualAudio(spec, native_sr) if spec is not None else None
                if virtual is not None and spec.get("zero", True):
                    with self._stream_lock:
                        if my_token != self._play_token or stop_requested.is_set():
                            return
                        self.fade_parameters = (0.0, 0.0, 0.0)
                try:
                    if virtual is not None:
                        raise LookupError("Pista virtual")
                    candidate = sf.SoundFile(local_path)
                    if candidate.frames * candidate.channels * 4 > 32 * 1024 * 1024:
                        file_stream = candidate
                        samplerate = candidate.samplerate
                        first_frame, last_frame = 0, candidate.frames
                        if trim_silence:
                            window = max(1, int(samplerate * .01))
                            threshold = 10.0 ** (float(silence_db) / 20.0)
                            scanner = NativeTrackReader.open(sf, candidate, 0, last_frame, samplerate)

                            def cancelled():
                                return my_token != self._play_token or stop_requested.is_set()

                            # Scan groups of 10 ms windows with one read per group.
                            def scan_windows(reverse=False):
                                if scanner is not None:
                                    hit = scanner.scan(window, threshold, reverse, cancelled)
                                    if hit is not NotImplemented:
                                        return hit
                                count = (last_frame + window - 1) // window
                                cursor = count if reverse else 0
                                while (cursor > 0 if reverse else cursor < count):
                                    if cancelled():
                                        return None
                                    lo = max(0, cursor - 64) if reverse else cursor
                                    hi = cursor if reverse else min(count, cursor + 64)
                                    candidate.seek(lo * window)
                                    block = candidate.read((hi - lo) * window, dtype="float32", always_2d=True)[:, :2]
                                    if not len(block):
                                        return None
                                    hit = audible_window(block, window, threshold, reverse)
                                    if hit is not None:
                                        return (lo + hit) * window
                                    cursor = lo if reverse else hi
                                return None
                            first = scan_windows()
                            if my_token != self._play_token or stop_requested.is_set():
                                return
                            if first is not None:
                                last = scan_windows(True)
                                if my_token != self._play_token or stop_requested.is_set():
                                    return
                                if last is not None:
                                    margin = int(samplerate * .03)
                                    first_frame = max(0, first - margin)
                                    last_frame = min(last_frame, last + window + margin)
                            scanner = None
                        candidate.seek(first_frame)
                        total_frames = last_frame - first_frame
                        track_reader = NativeTrackReader.open(sf, candidate, first_frame, last_frame, native_sr)
                        if track_reader is not None:
                            total_frames = track_reader.total
                            samplerate = native_sr
                        elif samplerate != native_sr and total_frames:
                            stream_resampler = _StreamingResampler(candidate, first_frame, last_frame, native_sr)
                            total_frames = stream_resampler.total
                            samplerate = native_sr
                    else:
                        candidate.close()
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    if file_stream is not None:
                        file_stream.close()
                        file_stream = None
                        stream_resampler = None
                        track_reader = None
                if virtual is not None:
                    samplerate = native_sr
                    total_frames = virtual.total
                elif file_stream is None:
                    data, samplerate = read_audio_file(local_path)
                    data = ensure_stereo_float32(data)
                    if not len(data):
                        raise RuntimeError('Archivo sin audio')
                    if trim_silence and len(data):
                        # Analizar ventanas de 10 ms, conservando 30 ms de margen.
                        window = max(1, int(samplerate * .01))
                        threshold = 10.0 ** (float(silence_db) / 20.0)
                        def audible(start):
                            return peak_level(data[start:start + window]) >= threshold
                        first = 0
                        while first < len(data) and not audible(first):
                            if my_token != self._play_token or stop_requested.is_set():
                                return
                            first += window
                        if first < len(data):
                            last = ((len(data) - 1) // window) * window
                            while last > first and not audible(last):
                                if my_token != self._play_token or stop_requested.is_set():
                                    return
                                last -= window
                            margin = int(samplerate * .03)
                            data = data[max(0, first - margin):min(len(data), last + window + margin)]
    
                    if samplerate != native_sr:
                        data = resample_stereo(data, samplerate, native_sr)
                        samplerate = native_sr
                    total_frames = len(data)
                if not total_frames:
                    raise RuntimeError("Archivo sin audio")

                channels = min(2, max(1, max_ch))

                try:
                    buffer_ms = int(getattr(config, 'audio_buffer_ms', 500))
                except (TypeError, ValueError):
                    buffer_ms = 500
                if buffer_ms not in (100, 250, 500, 1000, 2000):
                    buffer_ms = 500
                local_stream = None if device_id == -2 else sd.OutputStream(
                    samplerate=samplerate,
                    device=target_dev,
                    extra_settings=_shared_audio_settings(target_dev, 'output'),
                    channels=channels,
                    blocksize=1024,
                    dtype='float32',
                    latency=buffer_ms / 1000.0
                )
                with self._stream_lock:
                    if my_token != self._play_token or stop_requested.is_set():
                        if local_stream is not None:
                            local_stream.close()
                        return
                    self._stream = local_stream
                if getattr(config, 'audio_mmcss_enabled', True):
                    mmcss = _enter_audio_mmcss()
                native_output = None
                if local_stream is not None:
                    local_stream.start()
                    native_output = NativeBlockingOutput.open(sd, local_stream, channels)

                reserve = 0.14 if local_stream is None and send_to_broadcast and engine and engine.master_bus else 0.0
                timeline = DeckTimeline(samplerate, total_frames, local_stream is None, reserve, stop_requested)
                with self._stream_lock:
                    if my_token != self._play_token or stop_requested.is_set():
                        return
                    self._timeline = timeline
                    self.duration_seconds = total_frames / samplerate
                pos = 0
                block_size = 1024
                duck_factor = 1.0

                while pos < total_frames and my_token == self._play_token and not stop_requested.is_set():
                    if self.deck_num != 92 and engine and engine.is_ducking_needed() and send_to_broadcast:
                        att_pct = getattr(config, 'ducking_attenuation_pct', 30) if config else 30
                        target_duck = att_pct / 100.0
                    else:
                        target_duck = 1.0

                    if virtual is not None:
                        raw = virtual.read(pos, block_size)
                    elif track_reader is not None:
                        raw = track_reader.read(pos, min(block_size, total_frames - pos))
                    elif stream_resampler is not None:
                        raw = stream_resampler.read(pos, min(block_size, total_frames - pos))
                    elif file_stream is not None:
                        raw = ensure_stereo_float32(file_stream.read(min(block_size, total_frames - pos), dtype='float32', always_2d=True))
                    else:
                        raw = data[pos:pos + block_size]
                    if not len(raw):
                        break
                    fade_in, fade_out, overlap = self.fade_parameters
                    chunk, duck_factor = process_deck_audio(
                        raw, duck_factor, target_duck, self.volume_pct / 100.0, pos,
                        total_frames, fade_in * samplerate, fade_out * samplerate,
                        getattr(self, 'fade_curve', 'linear'),
                    )
                    flat = chunk.copy() if use_dsp and engine and engine.dsp and getattr(engine.dsp, 'enabled', False) else chunk
                    if use_dsp and engine and engine.dsp and getattr(engine.dsp, 'enabled', False):
                        try:
                            chunk = engine.dsp.process_master(chunk, sample_rate=samplerate)
                        except Exception:
                            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                            pass

                    chunk = ensure_stereo_float32(chunk)

                    if my_token != self._play_token or stop_requested.is_set():
                        break

                    if native_output is not None:
                        if native_output.write(chunk):
                            underflows += 1
                    elif local_stream is not None:
                        out_chunk = chunk[:, :1] if channels == 1 else chunk
                        if local_stream.write(np.ascontiguousarray(out_chunk, dtype=np.float32)):
                            underflows += 1

                    with self._stream_lock:
                        if my_token != self._play_token or stop_requested.is_set():
                            break
                        if send_to_broadcast and engine and engine.master_bus:
                            engine.master_bus.submit_audio(self.source_id, chunk, samplerate, dry=flat)

                    if pos == 0 and on_started is not None:
                        on_started()
                    progress = timeline.advance(len(chunk), overlap, self.signal_bridge is not None)
                    if progress is None:
                        break
                    pos, transition = progress
                    with self._stream_lock:
                        if my_token != self._play_token or stop_requested.is_set():
                            break
                        self.position_seconds = pos / samplerate
                    if transition and self.signal_bridge is not None:
                        self.signal_bridge.transition_ready.emit(self.deck_num, my_token)

                if my_token == self._play_token and not stop_requested.is_set():
                    completed_normally = timeline.finish()

            except Exception as e:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                print(f"Error en reproducción: {e}")
                if on_error is not None and my_token == self._play_token and not stop_requested.is_set():
                    on_error(str(e))
                if not stop_requested.is_set():
                    completed_normally = True
            finally:
                if file_stream is not None:
                    file_stream.close()
                if remote_temp is not None:
                    remote_temp.cleanup()
                if mmcss:
                    mmcss[0].AvRevertMmThreadCharacteristics(mmcss[1])
                if underflows:
                    logging.getLogger(__name__).warning('Audio: %s cortes de búfer en %s', underflows, self.name)
                with self._stream_lock:
                    if self._stream is local_stream:
                        self._stream = None
                    if self._timeline is timeline:
                        self._timeline = None
                if local_stream is not None:
                    try:
                        local_stream.stop()
                        local_stream.close()
                    except Exception:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        pass

                with self._stream_lock:
                    if my_token == self._play_token:
                        if engine and engine.master_bus and send_to_broadcast and not completed_normally:
                            engine.master_bus.clear_source(self.source_id)
                        if not stop_requested.is_set():
                            self.is_playing = False
                            self.current_track = "Detenido"
                            if completed_normally and self.signal_bridge is not None:
                                self.signal_bridge.track_finished.emit(self.deck_num, my_token)

        threading.Thread(target=_run, daemon=True).start()


class DeckListWidget(QListWidget):
    """Lista navegable con identidad accesible estable y estado independiente."""
    activated_key = Signal()

    def __init__(self, deck_title: str, parent=None):
        super().__init__(parent)
        self.deck_title = deck_title
        self._spoken_message = ""
        self._announce_deck_on_focus = False
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setMinimumHeight(72)
        self.setAccessibleName(deck_title)
        self._speak_timer = QTimer(self)
        self._speak_timer.setSingleShot(True)
        self._speak_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._speak_timer.setInterval(10)
        self._speak_timer.timeout.connect(self._speak_if_focused)

    def set_tracks(self, entries):
        entries = list(entries)
        old = [(self.item(i).data(Qt.UserRole), self.item(i).text()) for i in range(self.count())]
        if old == entries:
            return
        row = self.currentRow()
        if [x[0] for x in old] == [x[0] for x in entries]:
            for i, (_, label) in enumerate(entries):
                if self.item(i).text() != label:
                    self.item(i).setText(label)
            return
        marked_paths = {self.item(i).data(Qt.UserRole) for i in range(self.count()) if self.item(i).data(Qt.UserRole + 1)}
        focused_path = self.currentItem().data(Qt.UserRole) if self.currentItem() else None
        self.setUpdatesEnabled(False)
        self.clear()
        for path, label in entries:
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, path)
            item.setData(Qt.UserRole + 1, path in marked_paths)
            item.setCheckState(Qt.Checked if path in marked_paths else Qt.Unchecked)
            self.addItem(item)
        if entries:
            matching = [i for i, (path, _) in enumerate(entries) if path == focused_path]
            selected_row = min(matching, key=lambda i: abs(i-row)) if matching else max(0, min(row, len(entries)-1))
            self.setCurrentRow(selected_row)
        self.setUpdatesEnabled(True)

    def keyboardSearch(self, search):
        pass

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.SelectAll):
            for i in range(self.count()):
                item = self.item(i)
                item.setData(Qt.UserRole + 1, True)
                item.setCheckState(Qt.Checked)
            accessibility.speak_player(f"{self.count()} pistas seleccionadas", interrupt=True)
            event.accept()
            return
        if event.key() == Qt.Key_Space:
            item = self.currentItem()
            if item is not None:
                marked = not bool(item.data(Qt.UserRole + 1))
                item.setData(Qt.UserRole + 1, marked)
                item.setCheckState(Qt.Checked if marked else Qt.Unchecked)
                accessibility.speak_player(item.text() + (", seleccionada" if marked else ", deseleccionada"), interrupt=True)
            event.accept()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.activated_key.emit()
            event.accept()
            return
        super().keyPressEvent(event)
        if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_Left, Qt.Key_Right,
                           Qt.Key_Home, Qt.Key_End, Qt.Key_PageUp, Qt.Key_PageDown):
            self._announce_deck_on_focus = False
            self._speak_timer.start()

    def set_status(self, track_or_status, state_label="", duration_sec=0.0,
                   play_time_str="", is_random=False):
        self._spoken_message = f"{track_or_status}, {state_label}".strip(", ")
        # No reemplazar las pistas ni el nombre accesible al cambiar de estado.

    def _speak_if_focused(self):
        if accessibility is not None and (self.hasFocus() or self.viewport().hasFocus()):
            item = self.currentItem()
            msg = "Sin pistas"
            if item:
                label, sep, track_type = item.text().rpartition(" | Tipo de pista: ")
                state = ", seleccionada" if item.data(Qt.UserRole + 1) else ", no seleccionada"
                msg = (label.replace(" | ", ", ") + state + ", Tipo de pista: " + track_type) if sep else item.text().replace(" | ", ", ") + state
            if self._announce_deck_on_focus:
                msg = f"{self.deck_title}, {msg}"
            self._announce_deck_on_focus = False
            accessibility.speak_player(msg, interrupt=True)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self.count() and self.currentRow() < 0:
            self.setCurrentRow(0)
        self._announce_deck_on_focus = True
        self._speak_timer.start()

    def focusOutEvent(self, event):
        self._speak_timer.stop()
        self._announce_deck_on_focus = False
        super().focusOutEvent(event)
