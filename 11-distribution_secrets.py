"""Protect distribution passwords with the operating system credential store."""
import base64
import hashlib
import os
import sys

def _account(path):
    return hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()

def protect(password, path):
    if not password:
        return {}
    if sys.platform == "win32":
        import win32crypt
        blob = win32crypt.CryptProtectData(password.encode("utf-8"), "SRB distribution", None, None, None, 1)
        return {"password_dpapi": base64.b64encode(blob).decode("ascii")}
    import keyring
    account = _account(path)
    keyring.set_password("Servicios Radio Broadcaster distribution", account, password)
    return {"password_keyring": account}

def recover(config):
    if config.get("password_dpapi"):
        import win32crypt
        _, raw = win32crypt.CryptUnprotectData(base64.b64decode(config["password_dpapi"], validate=True), None, None, None, 1)
        return raw.decode("utf-8")
    if config.get("password_keyring"):
        import keyring
        value = keyring.get_password("Servicios Radio Broadcaster distribution", config["password_keyring"])
        if value is None:
            raise RuntimeError("Credencial de distribución no disponible")
        return value
    return config.get("password", "")
