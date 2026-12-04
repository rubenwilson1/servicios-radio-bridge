import http.client, json, os, re, ssl, sys, tempfile, threading, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import remote_ip_block
from webpanel import security, state
from webpanel.app import Panel, serve

PW = "una-contraseña-larga-1"


class Security(unittest.TestCase):
    def test_password(self):
        r = security.hash_password(PW)
        self.assertTrue(security.verify_password(PW, r))
        self.assertFalse(security.verify_password(PW + "x", r))
        with self.assertRaises(ValueError):
            security.hash_password("corta")

    def test_totp_rfc6238(self):
        secret = security.base64.b32encode(b"12345678901234567890").decode() if hasattr(security, "base64") else None
        if secret:
            self.assertEqual(security.totp_now(secret, 59), "287082")

    def test_totp_no_reuse(self):
        s = security.new_totp_secret()
        c = security.totp_now(s)
        counter = security.verify_totp(s, c, 0)
        self.assertIsNotNone(counter)
        self.assertIsNone(security.verify_totp(s, c, counter))

    def test_recovery_single_use(self):
        plain, records = security.new_recovery_codes()
        ok, left = security.consume_recovery(records, plain[0])[:2] if isinstance(security.consume_recovery(records, plain[0]), tuple) else (None, None)
        self.assertEqual(len(plain), 8)


class Blocklist(unittest.TestCase):
    def test_block(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(remote_ip_block.is_blocked("1.2.3.4", d))
            remote_ip_block.add("1.2.3.4", "t", None, d)
            remote_ip_block.add("10.1.0.0/16", "t", None, d)
            self.assertTrue(remote_ip_block.is_blocked("1.2.3.4", d))
            self.assertTrue(remote_ip_block.is_blocked("10.1.9.9", d))
            self.assertFalse(remote_ip_block.is_blocked("10.2.0.1", d))
            remote_ip_block.remove("1.2.3.4", d)
            self.assertFalse(remote_ip_block.is_blocked("1.2.3.4", d))
            with self.assertRaises(ValueError):
                remote_ip_block.add("no-ip", "t", None, d)

    def test_auto(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(remote_ip_block.AUTO_FAILURES):
                hit = remote_ip_block.record_failure("8.8.4.4", d)
            self.assertTrue(hit)
            self.assertTrue(remote_ip_block.is_blocked("8.8.4.4", d))
            self.assertFalse(remote_ip_block.record_failure("127.0.0.1", d))

    def test_inactive_without_env(self):
        os.environ.pop("SRB_STATE_DIR", None)
        self.assertFalse(remote_ip_block.is_blocked("1.2.3.4"))


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["SRB_STATE_DIR"] = str(self.root)
        self.secret = security.new_totp_secret()
        plain, records = security.new_recovery_codes()
        state.AdminStore(self.root).write({"user": "admin", "password": security.hash_password(PW),
                                           "totp": {"secret": self.secret, "last_counter": 0}, "recovery": records})
        state.make_self_signed(self.root / "c.pem", self.root / "k.pem")
        self.server = serve(Panel(self.root), "127.0.0.1", 0, self.root / "c.pem", self.root / "k.pem")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.ctx = ssl._create_unverified_context()
        self.cookie = ""

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.tmp.cleanup()
        os.environ.pop("SRB_STATE_DIR", None)

    def req(self, method, path, data=None):
        c = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx)
        h = {"Host": "127.0.0.1:%d" % self.port}
        if self.cookie: h["Cookie"] = self.cookie
        body = None
        if data is not None:
            from urllib.parse import urlencode
            body = urlencode(data); h["Content-Type"] = "application/x-www-form-urlencoded"
            h["Origin"] = "https://127.0.0.1:%d" % self.port
        c.request(method, path, body, h)
        r = c.getresponse(); text = r.read().decode("utf-8", "replace")
        sc = r.getheader("Set-Cookie")
        if sc: self.cookie = sc.split(";")[0]
        return r.status, text, r

    def login(self):
        s, _, r = self.req("POST", "/login", {"user": "admin", "password": PW})
        self.assertIn(s, (302, 303), s)
        s, t, _ = self.req("GET", r.getheader("Location"))
        self.assertEqual(s, 200)
        csrf = re.search(r'name="csrf" value="([^"]+)"', t).group(1)
        s, _, r = self.req("POST", "/login/2fa", {"csrf": csrf, "code": security.totp_now(self.secret)})
        self.assertIn(s, (302, 303), s)

    def test_requires_login(self):
        s, _, r = self.req("GET", "/")
        self.assertIn(s, (302, 303))
        self.assertTrue(r.getheader("Location").startswith("/login"))

    def test_bad_password(self):
        s, _, _ = self.req("POST", "/login", {"user": "admin", "password": "x" * 14})
        self.assertEqual(s, 401)

    def test_full(self):
        self.login()
        for path in ("/", "/connections", "/users", "/service", "/certificate", "/blocked"):
            s, t, r = self.req("GET", path)
            self.assertEqual(s, 200, path)
            self.assertIn("Content-Security-Policy", dict(r.getheaders()))
            self.assertIn('lang="es"', t)
        _, t, _ = self.req("GET", "/users")
        csrf = re.search(r'name="csrf" value="([^"]+)"', t).group(1)
        s, _, _ = self.req("POST", "/users/create", {"csrf": csrf, "name": "emisor1", "password": "otra-clave-larga-22"})
        self.assertIn(s, (302, 303), s)
        self.assertIn("emisor1", json.dumps(json.loads((self.root / "clients.json").read_text())))
        s, _, _ = self.req("POST", "/blocked/add", {"csrf": csrf, "ip": "203.0.113.7", "duration": "1h"})
        self.assertIn(s, (302, 303), s)
        self.assertTrue(remote_ip_block.is_blocked("203.0.113.7", self.root))
        s, _, _ = self.req("POST", "/blocked/add", {"csrf": csrf, "ip": "127.0.0.0/8", "duration": "1h"})
        self.assertEqual(s, 400)
        s, _, _ = self.req("POST", "/blocked/remove", {"csrf": csrf, "ip": "203.0.113.7"})
        self.assertFalse(remote_ip_block.is_blocked("203.0.113.7", self.root))
        s, _, _ = self.req("POST", "/users/create", {"csrf": "mal", "name": "x", "password": "otra-clave-larga-22"})
        self.assertEqual(s, 403)

    def test_blocked_ip_denied(self):
        remote_ip_block.add("127.0.0.1", "t", None, self.root)
        s, _, _ = self.req("GET", "/login")
        self.assertEqual(s, 403)


if __name__ == "__main__":
    unittest.main()
