"""Lista de IP bloqueadas, compartida por el panel, el puente y la distribución.

Solo actúa si existe la variable de entorno SRB_STATE_DIR (servidor Linux). Sin ella, no hace nada.
La lista vive en SRB_STATE_DIR/blocked-ips.json. Admite IP sueltas y redes CIDR.
"""
import ipaddress
import json
import os
import tempfile
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

AUTO_FAILURES = 10
AUTO_WINDOW = 600
AUTO_DURATION = 24 * 3600

_cache = {"key": None, "entries": []}
_failures = {}
_lock = threading.Lock()


def _root(root=None):
    value = root or os.environ.get("SRB_STATE_DIR")
    return Path(value) if value else None


def _path(root=None):
    base = _root(root)
    return base / "blocked-ips.json" if base else None


def normalize(text):
    """Devuelve IP o red en forma canónica, o lanza ValueError."""
    text = (text or "").strip()
    if not text or len(text) > 64:
        raise ValueError("Dirección no válida")
    if "/" in text:
        return str(ipaddress.ip_network(text, strict=False))
    return str(ipaddress.ip_address(text))


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("entries", [])
    except (FileNotFoundError, ValueError, OSError, AttributeError):
        return []


def entries(root=None):
    path = _path(root)
    if path is None:
        return []
    now = time.time()
    return [e for e in _read(path) if not e.get("until") or e["until"] > now]


def is_blocked(ip, root=None):
    path = _path(root)
    if path is None or not ip:
        return False
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return False
    if _cache["key"] != key:
        _cache["entries"] = _read(path)
        _cache["key"] = key
    try:
        address = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    now = time.time()
    for item in _cache["entries"]:
        if item.get("until") and item["until"] <= now:
            continue
        try:
            if "/" in item["ip"]:
                if address in ipaddress.ip_network(item["ip"], strict=False):
                    return True
            elif address == ipaddress.ip_address(item["ip"]):
                return True
        except (KeyError, ValueError):
            continue
    return False


def _mutate(change, root=None):
    path = _path(root)
    if path is None:
        raise RuntimeError("SRB_STATE_DIR no está definido")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(path) + ".lock", "a+")
    try:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        current = [e for e in _read(path) if not e.get("until") or e["until"] > now]
        current = change(current)
        fd, temporary = tempfile.mkstemp(prefix=".blocked-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"entries": current}, stream, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        lock.close()


def add(ip, reason="manual", seconds=None, root=None):
    ip = normalize(ip)
    until = time.time() + seconds if seconds else None
    def change(current):
        current = [e for e in current if e["ip"] != ip]
        current.append({"ip": ip, "reason": reason[:80], "since": time.time(), "until": until})
        return current
    _mutate(change, root)
    return ip


def remove(ip, root=None):
    ip = normalize(ip)
    _mutate(lambda current: [e for e in current if e["ip"] != ip], root)


def record_failure(ip, root=None):
    """Cuenta un fallo de autenticación. Tras AUTO_FAILURES en AUTO_WINDOW bloquea AUTO_DURATION."""
    if _path(root) is None or not ip:
        return False
    try:
        address = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if address.is_loopback:
        return False
    now = time.monotonic()
    with _lock:
        recent = [t for t in _failures.get(ip, []) if now - t < AUTO_WINDOW] + [now]
        _failures[ip] = recent
        if len(_failures) > 5000:
            for key in [k for k, v in _failures.items() if not v or now - v[-1] >= AUTO_WINDOW]:
                del _failures[key]
        trigger = len(recent) >= AUTO_FAILURES
        if trigger:
            _failures.pop(ip, None)
    if trigger:
        try:
            add(str(address), "automático: demasiados fallos", AUTO_DURATION, root)
        except (OSError, RuntimeError, ValueError):
            return False
        return True
    return False
