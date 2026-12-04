"""Contraseña, TOTP (RFC 6238), códigos de recuperación, límite de intentos y sesiones."""
import base64
import hashlib
import hmac
import secrets
import struct
import threading
import time
import urllib.parse

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MIN_PASSWORD = 12


def hash_password(password, salt=None):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise ValueError("La contraseña debe tener al menos %d caracteres" % MIN_PASSWORD)
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            maxmem=64 * 1024 * 1024, dklen=32)
    return {"salt": salt.hex(), "digest": digest.hex(), "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P}


def verify_password(password, record):
    try:
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["digest"])
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(record["n"]), r=int(record["r"]),
                                p=int(record["p"]), maxmem=64 * 1024 * 1024, dklen=len(expected))
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return False
    return hmac.compare_digest(digest, expected)


def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def _hotp(secret, counter, digits=6):
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 15
    value = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(value).zfill(digits)


def totp_now(secret, at=None):
    return _hotp(secret, int((time.time() if at is None else at) // 30))


def verify_totp(secret, code, last_counter=0, at=None, window=1):
    """Devuelve el contador aceptado o None. No admite reutilizar un contador ya usado."""
    code = (code or "").replace(" ", "")
    if len(code) != 6 or not code.isdigit():
        return None
    now = int((time.time() if at is None else at) // 30)
    accepted = None
    for counter in range(now - window, now + window + 1):
        if hmac.compare_digest(_hotp(secret, counter), code) and counter > last_counter:
            accepted = counter
    return accepted


def otpauth_uri(secret, account, issuer="Servicios Radio Bridge"):
    label = urllib.parse.quote("%s:%s" % (issuer, account))
    return "otpauth://totp/%s?secret=%s&issuer=%s&algorithm=SHA1&digits=6&period=30" % (
        label, secret, urllib.parse.quote(issuer))


def new_recovery_codes(count=8):
    """Devuelve (códigos en claro para mostrar una vez, registros con hash)."""
    plain, records = [], []
    for _ in range(count):
        code = "-".join(secrets.token_hex(2) for _ in range(3))
        plain.append(code)
        records.append(hash_recovery(code))
    return plain, records


def hash_recovery(code, salt=None):
    salt = salt or secrets.token_bytes(8)
    return {"salt": salt.hex(), "digest": hashlib.sha256(salt + normalize_recovery(code).encode()).hexdigest()}


def normalize_recovery(code):
    return (code or "").strip().lower().replace(" ", "")


def consume_recovery(records, code):
    """Devuelve la lista nueva sin el código usado, o None si no coincide."""
    code = normalize_recovery(code)
    found = None
    for index, record in enumerate(records):
        try:
            digest = hashlib.sha256(bytes.fromhex(record["salt"]) + code.encode()).hexdigest()
        except (KeyError, ValueError):
            continue
        if hmac.compare_digest(digest, record["digest"]):
            found = index
    if found is None:
        return None
    return records[:found] + records[found + 1:]


class RateLimiter:
    """Bloqueo creciente por clave: 5 fallos seguidos -> 1, 5, 15 minutos (máximo 15)."""
    LOCKS = (60, 300, 900)

    def __init__(self, threshold=5, clock=time.monotonic):
        self.threshold = threshold
        self.clock = clock
        self.state = {}
        self.lock = threading.Lock()

    def retry_after(self, key):
        with self.lock:
            entry = self.state.get(key)
            if not entry:
                return 0
            return max(0, int(entry["until"] - self.clock() + 0.999))

    def failure(self, key):
        with self.lock:
            entry = self.state.setdefault(key, {"fails": 0, "level": 0, "until": 0})
            entry["fails"] += 1
            if entry["fails"] >= self.threshold:
                entry["until"] = self.clock() + self.LOCKS[min(entry["level"], len(self.LOCKS) - 1)]
                entry["level"] += 1
                entry["fails"] = 0
            if len(self.state) > 5000:
                now = self.clock()
                for stale in [k for k, v in self.state.items() if v["until"] < now and v["fails"] == 0]:
                    del self.state[stale]

    def success(self, key):
        with self.lock:
            self.state.pop(key, None)


class Sessions:
    """Sesiones en memoria: etapa previa (solo contraseña) y sesión completa."""
    def __init__(self, idle=900, absolute=8 * 3600, pending=300, clock=time.monotonic):
        self.idle, self.absolute, self.pending_ttl, self.clock = idle, absolute, pending, clock
        self.items = {}
        self.lock = threading.Lock()

    def create(self, user, full):
        token = secrets.token_urlsafe(32)
        now = self.clock()
        with self.lock:
            self.items[token] = {"user": user, "full": full, "created": now, "seen": now,
                                 "csrf": secrets.token_urlsafe(24)}
        return token

    def get(self, token, full):
        if not token:
            return None
        with self.lock:
            item = self.items.get(token)
            if not item:
                return None
            now = self.clock()
            ttl = self.idle if item["full"] else self.pending_ttl
            if now - item["seen"] > ttl or now - item["created"] > self.absolute:
                del self.items[token]
                return None
            if item["full"] != full:
                return None
            item["seen"] = now
            return dict(item)

    def destroy(self, token):
        with self.lock:
            self.items.pop(token, None)

    def destroy_user(self, user):
        with self.lock:
            for token in [t for t, v in self.items.items() if v["user"] == user]:
                del self.items[token]
