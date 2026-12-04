"""Lógica HTTP del panel: rutas, sesiones, CSRF, 2FA y servidor HTTPS."""
import http.server
import logging
import secrets
import socketserver
import ssl
import sys
import urllib.parse
from http import cookies
from pathlib import Path

import remote_ip_block
from . import pages, security, state

LOG = logging.getLogger("webpanel")
COOKIE = "__Host-srb_session"
MAX_BODY = 16384
USER_MIN_PASSWORD = 10
_DUMMY = security.hash_password("contraseña-ficticia-no-valida")


class Panel:
    def __init__(self, root=None, service=None, now=None):
        self.root = Path(root or state.state_root())
        self.admin = state.AdminStore(self.root)
        self.sessions = security.Sessions()
        self.ip_limit = security.RateLimiter()
        self.user_limit = security.RateLimiter()
        self.service = service or state
        from remote_bridge_credentials import Credentials
        self.credentials = Credentials(self.root)

    # ---- utilidades
    def headers(self, nonce, extra=()):
        base = [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                ("Referrer-Policy", "no-referrer"), ("Strict-Transport-Security", "max-age=31536000"),
                ("Content-Security-Policy", "default-src 'none'; style-src 'nonce-%s'; form-action 'self'; "
                 "base-uri 'none'; frame-ancestors 'none'" % nonce)]
        return base + list(extra)

    def respond(self, status, html, nonce, extra=()):
        return status, self.headers(nonce, extra), html.encode("utf-8")

    def redirect(self, location, nonce, extra=()):
        return 303, self.headers(nonce, [("Location", location)] + list(extra)), b""

    def cookie_header(self, token, clear=False):
        c = "%s=%s; Path=/; HttpOnly; Secure; SameSite=Strict" % (COOKIE, "" if clear else token)
        return ("Set-Cookie", c + ("; Max-Age=0" if clear else ""))

    def token_of(self, headers):
        raw = headers.get("Cookie", "")
        try:
            jar = cookies.SimpleCookie()
            jar.load(raw)
            return jar[COOKIE].value if COOKIE in jar else None
        except cookies.CookieError:
            return None

    def same_origin(self, headers):
        origin = headers.get("Origin")
        if not origin:
            return True
        host = headers.get("Host", "")
        return urllib.parse.urlparse(origin).netloc == host

    def form(self, body):
        try:
            parsed = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
        except (UnicodeDecodeError, ValueError):
            return {}
        return {k: v[0] for k, v in parsed.items() if len(v[0]) <= 1024}

    # ---- punto de entrada
    def handle(self, method, target, headers, body, client_ip):
        nonce = secrets.token_urlsafe(12)
        if remote_ip_block.is_blocked(client_ip, self.root):
            return 403, [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")], b"Acceso denegado\n"
        url = urllib.parse.urlparse(target)
        path, query = url.path, urllib.parse.parse_qs(url.query)
        if method not in ("GET", "POST"):
            return self.respond(405, pages.error_page(nonce, "Método no permitido", "Método no permitido."), nonce)
        if method == "POST" and not self.same_origin(headers):
            return self.respond(403, pages.error_page(nonce, "Prohibido", "Origen no permitido."), nonce)
        data = self.form(body) if method == "POST" else {}
        token = self.token_of(headers)
        try:
            if path == "/login":
                return self.login(method, data, nonce, client_ip, token)
            if path == "/login/2fa":
                return self.login_2fa(method, data, nonce, client_ip, token)
            session = self.sessions.get(token, True)
            if not session:
                return self.redirect("/login", nonce)
            if method == "POST" and not secrets.compare_digest(data.get("csrf", ""), session["csrf"]):
                return self.respond(403, pages.error_page(nonce, "Prohibido", "Formulario caducado. Vuelve a cargar la página."), nonce)
            return self.route(method, path, query, data, nonce, session, token)
        except Exception:
            LOG.exception("Error interno")
            return self.respond(500, pages.error_page(nonce, "Error", "Error interno del panel."), nonce)

    # ---- inicio de sesión
    def locked(self, nonce, keys, render):
        wait = max(self.ip_limit.retry_after(keys[0]), self.user_limit.retry_after(keys[1]))
        if wait:
            extra = [("Retry-After", str(wait))]
            return self.respond(429, render("Demasiados intentos. Espera %d segundos." % wait), nonce, extra)
        return None

    def login(self, method, data, nonce, ip, token):
        if method == "GET":
            note = "Contraseña cambiada. Inicia sesión de nuevo." if data.get("_m") == "password" else ""
            return self.respond(200, pages.login_page(nonce, note), nonce)
        admin = self.admin.read()
        name = (data.get("user") or "")[:128]
        keys = ("ip:" + ip, "user:" + name.lower())
        blocked = self.locked(nonce, keys, lambda text: pages.login_page(nonce, text))
        if blocked:
            return blocked
        record = admin["password"] if admin else _DUMMY
        valid = security.verify_password(data.get("password", ""), record)
        if not (admin and valid and name == admin["user"]):
            self.ip_limit.failure(keys[0])
            self.user_limit.failure(keys[1])
            remote_ip_block.record_failure(ip, self.root)
            return self.respond(401, pages.login_page(nonce, "Usuario o contraseña incorrectos."), nonce)
        pending = self.sessions.create(name, False)
        return self.redirect("/login/2fa", nonce, [self.cookie_header(pending)])

    def login_2fa(self, method, data, nonce, ip, token):
        session = self.sessions.get(token, False)
        admin = self.admin.read()
        if not session or not admin:
            return self.redirect("/login", nonce)
        if method == "GET":
            return self.respond(200, pages.totp_page(nonce, session["csrf"]), nonce)
        if not secrets.compare_digest(data.get("csrf", ""), session["csrf"]):
            return self.respond(403, pages.error_page(nonce, "Prohibido", "Formulario caducado."), nonce)
        keys = ("ip:" + ip, "totp:" + admin["user"].lower())
        blocked = self.locked(nonce, keys, lambda text: pages.totp_page(nonce, session["csrf"], text))
        if blocked:
            return blocked
        code = (data.get("code") or "").strip()
        accepted = security.verify_totp(admin["totp"]["secret"], code, admin["totp"].get("last_counter", 0))
        ok = False
        if accepted is not None:
            admin["totp"]["last_counter"] = accepted
            ok = True
        else:
            rest = security.consume_recovery(admin.get("recovery", []), code)
            if rest is not None:
                admin["recovery"] = rest
                ok = True
        if not ok:
            self.ip_limit.failure(keys[0])
            self.user_limit.failure(keys[1])
            remote_ip_block.record_failure(ip, self.root)
            return self.respond(401, pages.totp_page(nonce, session["csrf"], "Código incorrecto."), nonce)
        self.admin.write(admin)
        self.ip_limit.success(keys[0])
        self.user_limit.success(keys[1])
        self.user_limit.success("user:" + admin["user"].lower())
        self.sessions.destroy(token)
        full = self.sessions.create(admin["user"], True)
        self.sessions.items[full]["ip"] = ip
        LOG.info("Inicio de sesión correcto desde %s", ip)
        return self.redirect("/", nonce, [self.cookie_header(full)])

    # ---- páginas autenticadas
    def route(self, method, path, query, data, nonce, session, token):
        user, csrf = session["user"], session["csrf"]
        flash = (query.get("m") or [""])[0]
        if flash not in pages.MESSAGES:
            flash = ""
        ok = lambda html: self.respond(200, html, nonce)
        if method == "POST" and path == "/logout":
            self.sessions.destroy(token)
            return self.redirect("/login", nonce, [self.cookie_header("", clear=True)])
        if method == "GET":
            if path == "/":
                conns = state.connections(self.root)
                certs = [(n, state.certificate_info(p)) for n, p in self.cert_paths()]
                return ok(pages.dashboard(nonce, user, csrf, self.service.service_status(), conns,
                                          len(self.credentials.read()), flash, certs))
            if path == "/connections":
                return ok(pages.connections_page(nonce, user, csrf, state.connections(self.root), flash))
            if path == "/users":
                return ok(pages.users_page(nonce, user, csrf, self.credentials.read(), flash))
            if path == "/users/delete":
                name = (query.get("name") or [""])[0]
                if name not in self.credentials.read():
                    return self.redirect("/users", nonce)
                return ok(pages.delete_page(nonce, user, csrf, name))
            if path == "/service":
                return ok(pages.service_page(nonce, user, csrf, self.service.service_status(), flash))
            if path == "/certificate":
                return ok(pages.certificate_page(nonce, user, csrf,
                          [(n, p, state.certificate_info(p)) for n, p in self.cert_paths()]))
            if path == "/blocked":
                return ok(pages.blocked_page(nonce, user, csrf, remote_ip_block.entries(self.root), flash))
            if path == "/security":
                admin = self.admin.read()
                return ok(pages.security_page(nonce, user, csrf, len(admin.get("recovery", [])), flash))
            return self.respond(404, pages.error_page(nonce, "No encontrado", "Página no encontrada."), nonce, )
        return self.post(path, data, nonce, session, token)

    DURATIONS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "forever": None}

    def block_add(self, data, nonce, session, client_ip=None):
        user, csrf = session["user"], session["csrf"]
        entries = remote_ip_block.entries(self.root)
        def fail(text):
            return self.respond(400, pages.blocked_page(nonce, user, csrf, entries, "", text), nonce)
        try:
            ip = remote_ip_block.normalize(data.get("ip", ""))
        except ValueError:
            return fail("Dirección IP o red no válida. Ejemplos: 203.0.113.5 o 203.0.113.0/24.")
        duration = data.get("duration", "24h")
        if duration not in self.DURATIONS:
            return fail("Duración no válida.")
        import ipaddress
        mine = session.get("ip")
        if mine:
            net = ipaddress.ip_network(ip, strict=False)
            if ipaddress.ip_address(mine) in net:
                return fail("No puedes bloquear la dirección desde la que estás conectado.")
        remote_ip_block.add(ip, "manual: " + (data.get("reason") or "")[:60], self.DURATIONS[duration], self.root)
        LOG.info("IP bloqueada manualmente: %s", ip)
        return self.redirect("/blocked?m=blocked", nonce)

    def cert_paths(self):
        config = state.read_json(self.root / "config.json", {})
        return [("Certificado del puente", Path(config.get("certificate") or self.root / "remote-cert.pem")),
                ("Certificado del panel", self.root / "panel-cert.pem")]

    def post(self, path, data, nonce, session, token):
        user, csrf = session["user"], session["csrf"]
        redirect = lambda target, *extra: self.redirect(target, nonce, *extra)
        if path == "/connections/disconnect":
            try:
                state.request_disconnect(self.root, data.get("id", ""))
            except ValueError:
                return redirect("/connections")
            return redirect("/connections?m=disconnect")
        if path == "/users/create":
            name, password = (data.get("name") or "").strip(), data.get("password") or ""
            error = ""
            if not name or len(name) > 128 or any(ord(c) < 32 for c in name):
                error = "Nombre de usuario no válido."
            elif len(password) < USER_MIN_PASSWORD:
                error = "La contraseña debe tener al menos %d caracteres." % USER_MIN_PASSWORD
            if error:
                return self.respond(400, pages.users_page(nonce, user, csrf, self.credentials.read(), "", error), nonce)
            self.credentials.put_user(name, password)
            LOG.info("Usuario de emisor guardado: %s", name)
            return redirect("/users?m=created")
        if path == "/users/update":
            name, action = data.get("name", ""), data.get("action", "")
            users = self.credentials.read()
            if name in users and action == "toggle":
                self.credentials.set_enabled(name, not users[name].get("enabled"))
            elif name in users and action == "distribution":
                self.credentials.set_distribution(name, not users[name].get("distribution"))
            return redirect("/users?m=updated")
        if path == "/users/delete":
            users = self.credentials.read()
            if data.get("name") in users:
                del users[data["name"]]
                self.credentials.save(users)
                LOG.info("Usuario de emisor eliminado: %s", data["name"])
            return redirect("/users?m=deleted")
        if path == "/service":
            try:
                self.service.service_action(data.get("action", ""))
            except (ValueError, RuntimeError) as error:
                return self.respond(500, pages.service_page(nonce, user, csrf, self.service.service_status(), "",
                                                            str(error)), nonce)
            return redirect("/service?m=service")
        if path == "/blocked/add":
            return self.block_add(data, nonce, session)
        if path == "/blocked/remove":
            try:
                remote_ip_block.remove(data.get("ip", ""), self.root)
            except (ValueError, RuntimeError):
                pass
            return redirect("/blocked?m=unblocked")
        if path == "/security/password":
            admin = self.admin.read()
            if not security.verify_password(data.get("current", ""), admin["password"]):
                return self.respond(400, pages.security_page(nonce, user, csrf, len(admin.get("recovery", [])), "",
                                                             "Contraseña actual incorrecta."), nonce)
            try:
                admin["password"] = security.hash_password(data.get("new", ""))
            except ValueError as error:
                return self.respond(400, pages.security_page(nonce, user, csrf, len(admin.get("recovery", [])), "",
                                                             str(error)), nonce)
            self.admin.write(admin)
            self.sessions.destroy_user(admin["user"])
            return redirect("/login?m=password", [self.cookie_header("", clear=True)])
        if path == "/security/codes":
            admin = self.admin.read()
            accepted = security.verify_totp(admin["totp"]["secret"], data.get("code", ""),
                                            admin["totp"].get("last_counter", 0))
            if accepted is None:
                return self.respond(400, pages.security_page(nonce, user, csrf, len(admin.get("recovery", [])), "",
                                                             "Código incorrecto."), nonce)
            plain, records = security.new_recovery_codes()
            admin["recovery"], admin["totp"]["last_counter"] = records, accepted
            self.admin.write(admin)
            return self.respond(200, pages.security_page(nonce, user, csrf, len(records), "codes", "", plain), nonce)
        return self.respond(404, pages.error_page(nonce, "No encontrado", "Página no encontrada."), nonce)


def make_handler(panel):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15
        server_version = "SRBPanel"
        sys_version = ""

        def log_message(self, fmt, *args):
            LOG.info("%s %s", self.client_address[0], fmt % args)

        def run(self, method):
            length = int(self.headers.get("Content-Length") or 0) if method == "POST" else 0
            if length > MAX_BODY or length < 0:
                self.send_error(413)
                self.close_connection = True
                return
            body = self.rfile.read(length) if length else b""
            status, headers, payload = panel.handle(method, self.path, self.headers, body, self.client_address[0])
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True

        def do_GET(self):
            self.run("GET")

        def do_POST(self):
            self.run("POST")

        def do_HEAD(self):
            self.send_error(405)

    return Handler


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 32


def serve(panel, host, port, certificate, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate), str(key))
    server = Server((host, port), make_handler(panel))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    if host not in ("127.0.0.1", "::1", "localhost"):
        LOG.warning("El panel escucha en %s, no solo en local. Usa cortafuegos o VPN.", host)
    return server
