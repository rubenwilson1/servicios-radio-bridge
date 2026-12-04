"""Per-profile remote audio credentials."""
import os
import json
import hashlib
import hmac
import threading
import secrets
from remote_pcm import wire_bitrate, migrate_opus_bitrate

class RemoteUsers:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()

    def read(self):
        with self.lock:
            try:
                with open(self.path, encoding="utf-8") as f:
                    users = json.load(f)
                    for entry in users.values():
                        entry['maximum'] = migrate_opus_bitrate(entry.get('maximum', 256000), 256000)
                    return users
            except FileNotFoundError:
                return {}

    def save(self, users):
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(users, f, ensure_ascii=False)
            os.replace(tmp, self.path)

    def put(self, name, password, enabled=True, maximum=256000, create=False):
        name = name.strip()
        if not name or len(name) > 128 or not password and create:
            raise ValueError("Usuario o contraseña inválidos")
        with self.lock:
            users = self.read()
            if create and name in users:
                raise ValueError("El usuario ya existe")
            entry = dict(users.get(name, {}))
            if password:
                salt = secrets.token_bytes(16)
                entry.update(salt=salt.hex(), digest=self.digest(password, salt).hex())
            if not entry.get("digest"):
                raise ValueError("Se requiere contraseña")
            entry.update(enabled=bool(enabled), maximum=migrate_opus_bitrate(int(maximum), 256000))
            users[name] = entry
            self.save(users)

    @staticmethod
    def digest(password, salt):
        return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000)

    def authorize(self, name, password, bitrate):
        entry = self.read().get(name)
        if not entry or not entry.get("enabled") or wire_bitrate(bitrate) > wire_bitrate(entry["maximum"]):
            return False
        return hmac.compare_digest(self.digest(password, bytes.fromhex(entry["salt"])), bytes.fromhex(entry["digest"]))

    def remove(self, name):
        with self.lock:
            users = self.read()
            users.pop(name, None)
            self.save(users)
