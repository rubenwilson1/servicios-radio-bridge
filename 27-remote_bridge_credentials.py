"""Individual bridge credentials, stored as SHA-256 digests."""
import hashlib
import hmac
import json
import secrets
import os
import tempfile
from pathlib import Path

class Credentials:
    def __init__(self, root):
        self.path = Path(root) / "clients.json"

    def read(self):
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".clients-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def create(self, name):
        name = name.strip()
        if not name:
            raise ValueError("Nombre obligatorio")
        data = self.read()
        if name in data:
            raise ValueError("Ya existe esa credencial")
        token = secrets.token_urlsafe(32)
        data[name] = {"digest": hashlib.sha256(token.encode()).hexdigest(), "enabled": True}
        self.save(data)
        return token

    def set_enabled(self, name, enabled):
        data = self.read()
        data[name]["enabled"] = bool(enabled)
        self.save(data)

    def authorize(self, token):
        if isinstance(token, str):
            token = token.encode("utf-8")
        if not isinstance(token, bytes) or not token:
            return False
        digest = hashlib.sha256(token).hexdigest()
        return any(item.get("enabled") and item.get("digest") and hmac.compare_digest(digest, item["digest"])
                   for item in self.read().values())

    def put_user(self, name, password):
        name = name.strip()
        if not name or len(name) > 128 or not password:
            raise ValueError("Usuario o contraseña inválidos")
        data = self.read()
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000)
        data[name] = {"salt": salt.hex(), "password_digest": digest.hex(), "enabled": True,
                      "distribution": bool(data.get(name, {}).get("distribution", False))}
        self.save(data)

    def authorize_user(self, name, password):
        if not isinstance(name, str) or not isinstance(password, str) or not password:
            return False
        entry = self.read().get(name, {})
        if not entry.get("enabled") or not entry.get("password_digest"):
            return False
        try:
            salt = bytes.fromhex(entry["salt"])
            expected = bytes.fromhex(entry["password_digest"])
            if len(salt) != 16 or len(expected) != 32:
                return False
        except (KeyError, ValueError, TypeError):
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000)
        return hmac.compare_digest(digest, expected)

    def set_distribution(self, name, enabled):
        data = self.read()
        data[name]["distribution"] = bool(enabled)
        self.save(data)

    def authorize_distribution(self, name, password):
        if not self.authorize_user(name, password):
            return False
        entry = self.read().get(name, {})
        return bool(entry.get("enabled") and entry.get("distribution"))
