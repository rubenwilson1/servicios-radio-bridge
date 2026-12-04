"""Generate a persistent local TLS identity for remote audio."""
import datetime
import ipaddress
import os
import secrets
import socket
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

def _write_private(path, data):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)

def ensure_identity(directory, hostname=None):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert_path = root / "remote-cert.pem"
    key_path = root / "remote-key.pem"
    token_path = root / "remote-token.txt"
    hostname = hostname or socket.gethostname()
    if not cert_path.exists() and not key_path.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
        now = datetime.datetime.now(datetime.timezone.utc)
        try:
            name = x509.IPAddress(ipaddress.ip_address(hostname))
        except ValueError:
            name = x509.DNSName(hostname)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=365))
                .add_extension(x509.SubjectAlternativeName([name]), critical=False)
                .sign(key, hashes.SHA256()))
        _write_private(key_path, key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    if not cert_path.is_file() or not key_path.is_file():
        raise RuntimeError("Identidad TLS incompleta; revisar archivos del servidor remoto")
    if not token_path.exists():
        _write_private(token_path, secrets.token_urlsafe(32).encode("ascii"))
    return {"certificate": str(cert_path), "private_key": str(key_path),
            "token": token_path.read_text(encoding="ascii").strip()}
