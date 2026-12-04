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
    account = _account(path)
    root = os.environ.get("SRB_STATE_DIR")
    if root:  # servidor Linux sin llavero: archivo 0600 en el directorio de estado
        folder = os.path.join(root, "secrets")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        target = os.path.join(folder, account)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(password)
        return {"password_file": account}
    import keyring
    keyring.set_password("Servicios Radio Broadcaster distribution", account, password)
    return {"password_keyring": account}

def recover(config):
    if config.get("password_dpapi"):
        import win32crypt
        _, raw = win32crypt.CryptUnprotectData(base64.b64decode(config["password_dpapi"], validate=True), None, None, None, 1)
        return raw.decode("utf-8")
    if config.get("password_file"):
        name = config["password_file"]
        if not name.isalnum() or not os.environ.get("SRB_STATE_DIR"):
            raise RuntimeError("Credencial de distribución no disponible")
        with open(os.path.join(os.environ["SRB_STATE_DIR"], "secrets", name), encoding="utf-8") as stream:
            return stream.read()
    if config.get("password_keyring"):
        import keyring
        value = keyring.get_password("Servicios Radio Broadcaster distribution", config["password_keyring"])
        if value is None:
            raise RuntimeError("Credencial de distribución no disponible")
        return value
    return config.get("password", "")
