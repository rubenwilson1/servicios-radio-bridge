"""HTTP distribution request routing; origin retains listener authentication."""
import re
from urllib.parse import unquote, urlsplit

MAX_HEADER = 32768
USER = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")


def read_request(connection):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(min(4096, MAX_HEADER - len(data)))
        if not chunk:
            raise ValueError("Incomplete or oversized HTTP request")
        data.extend(chunk)
    head, extra = bytes(data).split(b"\r\n\r\n", 1)
    if extra:
        raise ValueError("Unexpected request body")
    lines = head.decode("iso-8859-1").split("\r\n")
    method, target, version = lines[0].split(" ")
    if method not in ("GET", "HEAD") or version not in ("HTTP/1.0", "HTTP/1.1"):
        raise ValueError("Unsupported HTTP request")
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise ValueError("Invalid HTTP header")
        name = name.lower()
        if name in headers:
            raise ValueError("Duplicate HTTP header")
        headers[name] = value.strip()
    if "transfer-encoding" in headers or headers.get("content-length", "0") != "0":
        raise ValueError("Request body not allowed")
    return method, target, headers


def route_mount(target, assigned_user=None):
    if not target.startswith("/") or target.startswith("//"):
        raise ValueError("Invalid request target")
    parsed = urlsplit(target)
    if parsed.fragment or parsed.query:
        raise ValueError("Unexpected query or fragment")
    path = unquote(parsed.path, errors="strict")
    if any(ord(c) < 32 or ord(c) == 127 for c in path) or "\\" in path:
        raise ValueError("Invalid mount")
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("Invalid mount")
    user = assigned_user or parts.pop(0)
    if not USER.fullmatch(user) or user in (".", "..") or not parts:
        raise ValueError("Invalid user or mount")
    return user, "/" + "/".join(parts)


def origin_request(method, mount, headers, secure):
    """Only forward listener headers; never forward credentials over public HTTP."""
    if not secure and "authorization" in headers:
        raise PermissionError("Listener credentials require HTTPS")
    lines = [f"{method} {mount} HTTP/1.0", "Connection: close"]
    for name in ("authorization", "icy-metadata", "user-agent"):
        if name in headers:
            value = headers[name]
            if any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError("Invalid header value")
            lines.append(f"{name}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1")
