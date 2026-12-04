"""Sonda rapida de duracion y listado de carpetas (nativa, con respaldo Python).

La duracion se lee de cabeceras en C++ (WAV, FLAC, OGG, MP3 con Xing/VBRI).
Cuando el formato no se resuelve con cabeceras, `duration()` devuelve None y el
llamador usa su lectura habitual con soundfile, que sigue siendo la fuente
exacta. Los resultados se guardan en una cache validada con tamano y fecha del
archivo, asi que una duracion nunca se devuelve como 0 "mientras se calcula":
o hay un valor real o no hay valor y el llamador lo calcula como siempre.

Nada aqui toca la interfaz ni la capa de accesibilidad.
"""
import ctypes
import os
import threading
import time

try:
    import native_mixer
except ImportError:  # pragma: no cover
    native_mixer = None

_FOLDER_TTL = 30.0
_MAX_CACHE = 20000

_lock = threading.Lock()
_durations = {}
_folders = {}
_configured = False


def _lib():
    global _configured
    if native_mixer is None:
        return None
    lib = getattr(native_mixer, "_lib", None)
    if lib is None or not hasattr(lib, "srb_media_duration"):
        return None
    if not _configured:
        lib.srb_media_duration.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_double)]
        lib.srb_media_duration.restype = ctypes.c_int
        lib.srb_dir_list.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                                     ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        lib.srb_dir_list.restype = ctypes.c_int
        _configured = True
    return lib


def available():
    return _lib() is not None


def _signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def remember(path, seconds):
    """Guarda una duracion calculada por otro camino (p. ej. soundfile)."""
    if not path or not seconds or seconds <= 0:
        return
    sig = _signature(path)
    if sig is None:
        return
    with _lock:
        if len(_durations) >= _MAX_CACHE:
            _durations.clear()
        _durations[path] = (sig, float(seconds))


def duration(path, use_native=True):
    """Duracion en segundos, o None si no se puede dar un valor fiable aqui."""
    if not path:
        return None
    sig = _signature(path)
    if sig is None:
        return None
    with _lock:
        hit = _durations.get(path)
    if hit is not None and hit[0] == sig:
        return hit[1]
    lib = _lib() if use_native else None
    if lib is None:
        return None
    try:
        out = ctypes.c_double(0.0)
        status = lib.srb_media_duration(os.fsencode(path) if os.name != "nt"
                                        else path.encode("utf-8"), ctypes.byref(out))
    except Exception:
        return None
    if status != 1 or out.value <= 0.0:
        return None
    remember(path, out.value)
    return out.value


def durations(paths, workers=8):
    """Duraciones de varias rutas en paralelo (el DLL libera el GIL). Dict ruta->valor|None."""
    paths = [p for p in dict.fromkeys(paths) if p]
    results = {}
    if len(paths) <= 1:
        for p in paths:
            results[p] = duration(p)
        return results
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(paths)))) as pool:
        for p, value in zip(paths, pool.map(duration, paths)):
            results[p] = value
    return results


def _scan(folder, extensions):
    lib = _lib()
    if lib is not None:
        wanted = "\n".join(e.lower() for e in extensions).encode("utf-8")
        raw = folder.encode("utf-8")
        needed = ctypes.c_size_t(0)
        count = lib.srb_dir_list(raw, wanted, None, 0, ctypes.byref(needed))
        if count >= 0:
            cap = needed.value + 1024
            buf = ctypes.create_string_buffer(cap)
            count = lib.srb_dir_list(raw, wanted, buf, cap, ctypes.byref(needed))
            if count >= 0 and needed.value <= cap:
                names = buf.raw[:needed.value - 1].decode("utf-8", "replace").split("\n")
                return [os.path.join(folder, n) for n in names if n]
    exts = tuple(e.lower() for e in extensions)
    found = []
    with os.scandir(folder) as it:
        for entry in it:
            if entry.name.lower().endswith(exts) and entry.is_file():
                found.append(os.path.join(folder, entry.name))
    return found


def audio_files(folder, extensions):
    """Archivos de audio de una carpeta con cache por fecha de carpeta. None si falla."""
    if not folder:
        return None
    try:
        mtime = os.stat(folder).st_mtime_ns
    except OSError:
        return None
    key = (os.path.normcase(os.path.abspath(folder)), tuple(extensions))
    now = time.monotonic()
    with _lock:
        hit = _folders.get(key)
    if hit is not None and hit[0] == mtime and now - hit[1] < _FOLDER_TTL:
        return list(hit[2])
    try:
        files = _scan(folder, extensions)
    except Exception:
        return None
    with _lock:
        if len(_folders) > 512:
            _folders.clear()
        _folders[key] = (mtime, now, files)
    return list(files)


def invalidate_folder(folder):
    key_prefix = os.path.normcase(os.path.abspath(folder))
    with _lock:
        for key in [k for k in _folders if k[0] == key_prefix]:
            _folders.pop(key, None)


def clear():
    with _lock:
        _durations.clear()
        _folders.clear()
