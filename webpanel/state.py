"""Acceso a los archivos del Bridge y al sistema (systemd, openssl). Sin dependencias externas."""
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

UNIT = "serviciosradiobridge.service"
DEFAULT_ROOT = "/var/lib/serviciosradiobridge"


def state_root():
    return Path(os.environ.get("SRB_STATE_DIR", DEFAULT_ROOT))


def atomic_write(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class AdminStore:
    """Un único administrador: contraseña (scrypt), secreto TOTP y códigos de recuperación."""
    def __init__(self, root):
        self.path = Path(root) / "panel-admin.json"

    def read(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def write(self, data):
        atomic_write(self.path, json.dumps(data, indent=2))


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return default


def connections(root):
    """Conexiones emparejadas publicadas por el servicio (status.json) y antigüedad del dato."""
    path = Path(root) / "status.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = max(0, time.time() - path.stat().st_mtime)
    except (FileNotFoundError, ValueError, OSError):
        return None
    return {"connections": data.get("connections", []), "pending": data.get("pending", 0),
            "total_bytes": data.get("total_bytes", 0), "age": age}


def request_disconnect(root, ident):
    if not re.fullmatch(r"[0-9a-f]{32}", ident or ""):
        raise ValueError("Identificador no válido")
    folder = Path(root) / "disconnect"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (ident + ".request")).write_text("", encoding="utf-8")


def service_status():
    try:
        result = subprocess.run(["systemctl", "is-active", UNIT], capture_output=True, text=True, timeout=10)
        return result.stdout.strip() or "desconocido"
    except (OSError, subprocess.SubprocessError):
        return "no disponible"


def service_action(action):
    if action not in ("start", "stop", "restart"):
        raise ValueError("Acción no permitida")
    try:
        result = subprocess.run(["sudo", "-n", "systemctl", action, UNIT], capture_output=True,
                                text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("No se pudo ejecutar systemctl") from error
    if result.returncode:
        raise RuntimeError("systemctl devolvió un error (%d)" % result.returncode)


def certificate_info(path):
    """Fin de validez, sujeto y huella SHA-256 con openssl. None si no existe o no se puede leer."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        out = subprocess.run(["openssl", "x509", "-in", str(path), "-noout", "-enddate", "-subject",
                              "-fingerprint", "-sha256"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode:
        return None
    info = {}
    for line in out.stdout.splitlines():
        if line.startswith("notAfter="):
            info["not_after"] = line.split("=", 1)[1].strip()
        elif line.startswith("subject="):
            info["subject"] = line.split("=", 1)[1].strip()
        elif "Fingerprint=" in line:
            info["fingerprint"] = line.split("=", 1)[1].strip()
    if "not_after" in info:
        try:
            check = subprocess.run(["openssl", "x509", "-in", str(path), "-noout", "-checkend", "0"],
                                   capture_output=True, text=True, timeout=10)
            info["expired"] = check.returncode != 0
            soon = subprocess.run(["openssl", "x509", "-in", str(path), "-noout", "-checkend", str(30 * 86400)],
                                  capture_output=True, text=True, timeout=10)
            info["expires_within_30_days"] = soon.returncode != 0
        except (OSError, subprocess.SubprocessError):
            pass
    return info


def make_self_signed(cert_path, key_path, common_name="localhost", days=825):
    """Certificado autofirmado con openssl para el panel (clave privada con permisos 600)."""
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", common_name):
        raise ValueError("Nombre de host no válido")
    Path(cert_path).parent.mkdir(parents=True, exist_ok=True)
    san = "subjectAltName=DNS:%s,DNS:localhost,IP:127.0.0.1" % common_name
    old = os.umask(0o077)
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-keyout", str(key_path),
                        "-out", str(cert_path), "-days", str(days), "-subj", "/CN=" + common_name,
                        "-addext", san], check=True, capture_output=True, timeout=60)
    finally:
        os.umask(old)
    os.chmod(key_path, 0o600)
