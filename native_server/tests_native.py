#!/usr/bin/env python3
"""Pruebas de integración del binario nativo srbbridge (solo stdlib).

Arranca `srbbridge service` y `srbbridge panel` con un directorio de estado
temporal y ejercita: emparejamiento TLS del puente, fallo de autenticación,
bloqueo de IP, túnel de distribución + audiencia HTTP con ICY, y el panel
(login + TOTP + crear usuario + bloquear IP).

Uso: python3 tests_native.py [ruta-al-binario]
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time

BINARY = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "srbbridge")
BRIDGE_PORT = 18766
DIST_PORT = 18000
PANEL_PORT = 12000

PASSWORDS = {"emisor": "ClaveDeEmisor123", "admin": "ClaveDePanel1234"}
TOTP_SECRET = base64.b32encode(secrets.token_bytes(20)).decode()


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)


def make_state(root):
    os.makedirs(root, exist_ok=True)
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", PASSWORDS["emisor"].encode(), salt, 600000)
    write_json(os.path.join(root, "clients.json"), {
        "emisor": {"salt": salt.hex(), "password_digest": digest.hex(),
                   "enabled": True, "distribution": True}})
    write_json(os.path.join(root, "config.json"), {
        "host": "127.0.0.1", "port": BRIDGE_PORT,
        "distribution": {"enabled": True, "host": "127.0.0.1", "port": DIST_PORT}})
    write_json(os.path.join(root, "panel-config.json"), {"host": "127.0.0.1", "port": PANEL_PORT})
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(PASSWORDS["admin"].encode(), salt=salt, n=32768, r=8, p=1,
                            dklen=64, maxmem=128 * 1024 * 1024)
    write_json(os.path.join(root, "panel-admin.json"), {
        "user": "admin",
        "password": {"salt": salt.hex(), "digest": digest.hex(), "n": 32768, "r": 8, "p": 1},
        "totp": {"secret": TOTP_SECRET, "last_counter": 0},
        "recovery": []})


def totp_code(secret, offset=0):
    counter = int(time.time() // 30) + offset
    key = base64.b32decode(secret)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    pos = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[pos:pos + 4])[0] & 0x7FFFFFFF
    return "%06d" % (value % 1000000)


class Started:
    def __init__(self, root):
        env = dict(os.environ, SRB_STATE_DIR=root)
        self.service = subprocess.Popen([BINARY, "service"], env=env,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.panel = subprocess.Popen([BINARY, "panel"], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", BRIDGE_PORT), timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("el puente no arrancó")
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", PANEL_PORT), timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("el panel no arrancó")
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", DIST_PORT), timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            raise RuntimeError("la distribución no arrancó")

    def stop(self):
        for proc in (self.service, self.panel):
            proc.terminate()
        for proc in (self.service, self.panel):
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def tls_socket(port):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(("127.0.0.1", port), timeout=10)
    return context.wrap_socket(raw, server_hostname="localhost")


def read_line(sock):
    data = b""
    while not data.endswith(b"\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("conexión cerrada esperando línea")
        data += chunk
    return data


def test_bridge_pairing():
    sender = tls_socket(BRIDGE_PORT)
    room = "SalaDePrueba-0123456789"
    sender.sendall(json.dumps({"user": "emisor", "password": PASSWORDS["emisor"],
                               "room": room, "role": "send"}).encode() + b"\n")
    receiver = tls_socket(BRIDGE_PORT)
    receiver.sendall(json.dumps({"user": "emisor", "password": PASSWORDS["emisor"],
                                 "room": room, "role": "receive"}).encode() + b"\n")
    assert read_line(sender) == b"OK\n", "el emisor no recibió OK"
    assert read_line(receiver) == b"OK\n", "el receptor no recibió OK"
    payload = b"audio-de-prueba" * 100
    sender.sendall(payload)
    got = b""
    while len(got) < len(payload):
        got += receiver.recv(len(payload) - len(got))
    assert got == payload, "los bytes no llegaron intactos al receptor"
    back = b"comandos-del-receptor"
    receiver.sendall(back)
    got = sender.recv(len(back))
    assert got == back, "el canal de vuelta falló"
    sender.close()
    receiver.close()


def test_bridge_bad_auth():
    sock = tls_socket(BRIDGE_PORT)
    sock.sendall(json.dumps({"user": "emisor", "password": "incorrecta",
                             "room": "SalaDePrueba-0123456789", "role": "send"}).encode() + b"\n")
    try:
        sock.settimeout(5)
        data = sock.recv(16)
        assert data == b"", "el servidor no cerró tras autenticación fallida"
    except (ConnectionResetError, BrokenPipeError):
        pass
    sock.close()


def test_bridge_blocked_ip(root):
    # Bloquea 127.0.0.1 como lo haría el sistema y comprueba que no se acepta.
    path = os.path.join(root, "blocked-ips.json")
    write_json(path, [{"ip": "127.0.0.1", "reason": "prueba", "since": time.time(),
                       "until": time.time() + 60}])
    time.sleep(0.3)
    sock = tls_socket(BRIDGE_PORT)
    try:
        sock.settimeout(5)
        sock.sendall(json.dumps({"user": "emisor", "password": PASSWORDS["emisor"],
                                 "room": "SalaDePrueba-0123456789", "role": "send"}).encode() + b"\n")
        data = sock.recv(16)
        assert data == b"", "una IP bloqueada no debería poder usar el puente"
    except (ConnectionResetError, ssl.SSLError, socket.timeout):
        pass
    finally:
        sock.close()
        os.unlink(path)


def send_frame(sock, kind, payload, name=b""):
    body = (struct.pack(">H", len(name)) + name if name else b"") + payload
    sock.sendall(bytes([kind]) + struct.pack(">I", len(body)) + body)


def _recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("conexión cerrada")
        data += chunk
    return data


def recv_frame(sock):
    header = _recv_exact(sock, 5)
    kind = header[0]
    size = struct.unpack(">I", header[1:5])[0]
    payload = _recv_exact(sock, size)
    return kind, payload


def test_distribution():
    # Túnel interno: prefacio en claro y TLS con el certificado interno,
    # como discover_internal_certificate / OriginTunnel del Python.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection(("127.0.0.1", DIST_PORT), timeout=10)
    raw.sendall(b"SRB-TLS/1\n")
    origin = context.wrap_socket(raw, server_hostname="srb-distribution.internal")
    origin.sendall(b"SRB-DISTRIBUTION/1\r\n")
    send_frame(origin, 1, json.dumps({"op": "login", "username": "emisor",
                                      "password": PASSWORDS["emisor"]}).encode())
    kind, payload = recv_frame(origin)
    reply = json.loads(payload)
    assert kind == 1 and reply.get("op") == "login_result" and reply.get("status") == 200, \
        "login del origen rechazado: %r" % reply

    # Audiencia: GET del mount con icy-metadata.
    http_conn = http.client.HTTPConnection("127.0.0.1", DIST_PORT, timeout=10)
    http_conn.request("GET", "/emisor/radio", headers={"Icy-Metadata": "1"})
    # El servidor pregunta al origen; respondemos autorizando. Entre medias
    # pueden llegar ping periódicos, que el origen contesta con pong.
    request = None
    deadline = time.time() + 15
    while time.time() < deadline:
        kind, payload = recv_frame(origin)
        message = json.loads(payload)
        if kind == 1 and message.get("op") == "ping":
            send_frame(origin, 1, json.dumps({"op": "pong"}).encode())
            continue
        if kind == 1 and message.get("op") == "authorize":
            request = message
            break
    assert request is not None and request.get("mount") == "/radio", "no llegó authorize: %r" % message
    send_frame(origin, 1, json.dumps({"op": "authorization_result", "id": request["id"],
                                      "status": 200, "title": "Radio Prueba"}).encode())
    response = http_conn.getresponse()
    assert response.status == 200, "audiencia rechazada: %d" % response.status
    assert response.getheader("icy-metaint") == "8192", "falta icy-metaint"

    # Audio: las tramas deben llegar a la audiencia con inyección ICY a 8192.
    # Hacen falta más de 8192 bytes de audio para ver el byte de metadatos.
    chunk = b"\xff\xfb" + b"A" * 4200
    send_frame(origin, 2, chunk, b"/radio")
    send_frame(origin, 2, chunk, b"/radio")
    body = response.read(8192 + 1)
    assert len(body) >= 8193
    # Los primeros 8192 bytes son audio; el byte siguiente es la longitud ICY.
    assert body[:4202] == chunk, "el audio no llegó al oyente"
    blocks = body[8192]
    meta = response.read(16 * blocks)
    assert b"StreamTitle='Radio Prueba';" in meta, "bloque ICY inesperado: %r" % meta
    http_conn.close()
    origin.close()


def panel_client():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return http.client.HTTPSConnection("127.0.0.1", PANEL_PORT, timeout=10, context=context)


def csrf_from(body):
    marker = 'name="csrf" value="'
    start = body.index(marker) + len(marker)
    return body[start:body.index('"', start)]


def test_panel():
    conn = panel_client()
    conn.request("GET", "/login")
    response = conn.getresponse()
    assert response.status == 200
    response.read()

    conn.request("POST", "/login",
                 body="user=admin&password=" + PASSWORDS["admin"],
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    response = conn.getresponse()
    cookie = response.getheader("Set-Cookie")
    assert response.status == 303 and cookie, "login de contraseña falló: %d" % response.status
    response.read()
    cookie = cookie.split(";")[0]

    conn.request("GET", "/login/2fa", headers={"Cookie": cookie})
    response = conn.getresponse()
    body = response.read().decode()
    assert response.status == 200
    csrf = csrf_from(body)

    code = totp_code(TOTP_SECRET)
    conn.request("POST", "/login/2fa",
                 body="csrf=%s&code=%s" % (csrf, code),
                 headers={"Content-Type": "application/x-www-form-urlencoded",
                          "Cookie": cookie})
    response = conn.getresponse()
    session_cookie = response.getheader("Set-Cookie")
    assert response.status == 303 and session_cookie, \
        "login TOTP falló: %d" % response.status
    response.read()
    session_cookie = session_cookie.split(";")[0]

    conn.request("GET", "/", headers={"Cookie": session_cookie})
    response = conn.getresponse()
    body = response.read().decode()
    assert response.status == 200 and "Resumen" in body, "dashboard no cargó"
    csrf = csrf_from(body) if 'name="csrf"' in body else None

    # Crear un usuario de emisor desde el panel.
    conn.request("POST", "/users/create",
                 body="csrf=%s&name=nueva-emisora&password=ClaveNueva123" % csrf,
                 headers={"Content-Type": "application/x-www-form-urlencoded",
                          "Cookie": session_cookie})
    response = conn.getresponse()
    assert response.status == 303, "crear usuario falló: %d" % response.status
    response.read()

    # Bloquear una IP desde el panel.
    conn.request("POST", "/blocked/add",
                 body="csrf=%s&ip=203.0.113.99&duration=1h&reason=prueba" % csrf,
                 headers={"Content-Type": "application/x-www-form-urlencoded",
                          "Cookie": session_cookie})
    response = conn.getresponse()
    assert response.status == 303, "bloquear IP falló: %d" % response.status
    response.read()

    conn.request("GET", "/blocked", headers={"Cookie": session_cookie})
    response = conn.getresponse()
    body = response.read().decode()
    assert response.status == 200 and "203.0.113.99" in body, "la IP bloqueada no aparece"
    conn.close()


def main():
    root = tempfile.mkdtemp(prefix="srb-test-")
    make_state(root)
    started = None
    tests = [("emparejamiento del puente", test_bridge_pairing),
             ("autenticación fallida", test_bridge_bad_auth),
             ("túnel de distribución y audiencia", test_distribution),
             ("panel completo", test_panel)]
    failed = 0
    try:
        started = Started(root)
        for name, func in tests:
            try:
                func()
                print("ok -", name)
            except Exception as error:
                failed += 1
                print("FALLO -", name, "-", error)
        try:
            test_bridge_blocked_ip(root)
            print("ok - IP bloqueada rechazada")
        except Exception as error:
            failed += 1
            print("FALLO - IP bloqueada rechazada -", error)
    finally:
        if started:
            started.stop()
        shutil.rmtree(root, ignore_errors=True)
    print("%d pruebas fallaron" % failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
