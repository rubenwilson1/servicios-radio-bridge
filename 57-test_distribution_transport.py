import socket
import unittest
import tempfile
from remote_bridge_credentials import Credentials
from remote_bridge_http_frames import TunnelFrames, CONTROL, AUDIO
from remote_bridge_http_tls import normalize_host

class DistributionTests(unittest.TestCase):
    def test_frames(self):
        a, b = socket.socketpair()
        with a, b:
            a.settimeout(2)
            b.settimeout(2)
            sender, receiver = TunnelFrames(a), TunnelFrames(b)
            sender.send_control({"op": "ping"})
            self.assertEqual(receiver.receive(), (CONTROL, {"op": "ping"}))
            sender.send_audio("/radio", b"audio")
            self.assertEqual(receiver.receive(), (AUDIO, ("/radio", b"audio")))

    def test_hostnames(self):
        self.assertEqual(normalize_host("Radio.Example.COM."), "radio.example.com")
        self.assertEqual(normalize_host("127.0.0.1"), "127.0.0.1")
        for host in ("../radio", "a..b", "-radio.example", "radio/example"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    normalize_host(host)

class CredentialTests(unittest.TestCase):
    def test_distribution_permission(self):
        with tempfile.TemporaryDirectory() as root:
            credentials = Credentials(root)
            credentials.put_user("radio", "test-password")
            self.assertFalse(credentials.authorize_distribution("radio", "test-password"))
            credentials.set_distribution("radio", True)
            self.assertTrue(credentials.authorize_distribution("radio", "test-password"))
            self.assertFalse(credentials.authorize_distribution("radio", "wrong"))
            credentials.set_enabled("radio", False)
            self.assertFalse(credentials.authorize_distribution("radio", "test-password"))

class AudienceTests(unittest.TestCase):
    def test_head_and_capacity(self):
        from remote_bridge_http_origin import OriginMountFeed
        from unittest.mock import Mock
        frames = Mock()
        mount = Mock()
        mount.http_auth_enabled = False
        mount.reserve_remote_listener.side_effect = [200, 503]
        feed = OriginMountFeed(frames, lambda: {"/radio": mount})
        def request(n, head=False):
            feed.control({"op": "authorize", "id": str(n).zfill(32),
                          "mount": "/radio", "secure": True, "head": head})
            return frames.send_control.call_args.args[0]["status"]
        self.assertEqual(request(1), 200)
        self.assertEqual(request(2), 503)
        self.assertEqual(request(3, True), 200)
        self.assertEqual(mount.reserve_remote_listener.call_count, 2)
        self.assertEqual(len(feed.reservations), 1)
        feed.release(str(1).zfill(32))
        self.assertFalse(feed.reservations)
        mount.release_remote_listener.assert_called_once_with(str(1).zfill(32))

    def test_private_head(self):
        from remote_bridge_http_origin import OriginMountFeed
        from unittest.mock import Mock
        frames, mount = Mock(), Mock()
        mount.http_auth_enabled = True
        mount.check_listener_credentials.return_value = False
        feed = OriginMountFeed(frames, lambda: {"/radio": mount})
        for secure, expected in ((False, 403), (True, 401)):
            feed.control({"op": "authorize", "id": "0"*32, "mount": "/radio",
                          "secure": secure, "head": True})
            self.assertEqual(frames.send_control.call_args.args[0]["status"], expected)
        mount.reserve_remote_listener.assert_not_called()

class ReconnectionTests(unittest.TestCase):
    def test_registry_reconnect(self):
        from remote_bridge_http_sessions import OriginRegistry, OriginSession, Audience
        from unittest.mock import Mock
        registry = OriginRegistry()
        old = OriginSession("radio", Mock())
        listener = Audience("/radio")
        old.audience[listener.id] = listener
        registry.register(old)
        registry.remove(old)
        self.assertTrue(listener.closed.is_set())
        self.assertTrue(old.closed.is_set())
        self.assertIsNone(registry.get("radio"))
        new = OriginSession("radio", Mock())
        registry.register(new)
        registry.remove(old)
        self.assertIs(registry.get("radio"), new)
        self.assertEqual(registry.statistics()["listeners"], 0)

class CertificateTests(unittest.TestCase):
    def test_certificate_host_matching(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from remote_bridge_http_tls import CertificateRegistry
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "radio.example.com")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("radio.example.com")]), False)
                .sign(key, hashes.SHA256()))
        with tempfile.TemporaryDirectory() as root:
            crt, pem = Path(root)/"cert.pem", Path(root)/"key.pem"
            crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            registry = CertificateRegistry()
            entry = {"host": "radio.example.com", "certificate": str(crt), "key": str(pem)}
            registry.replace([entry])
            self.assertTrue(registry.valid_for("radio.example.com"))
            self.assertFalse(registry.valid_for("other.example.com"))
            with self.assertRaises(ValueError):
                registry.replace([dict(entry, host="other.example.com")])
            self.assertTrue(registry.valid_for("radio.example.com"))

class InternalTunnelTests(unittest.TestCase):
    def test_internal_tls_without_public_certificate(self):
        import ssl
        from pathlib import Path
        from remote_bridge_http_tls import CertificateRegistry, internal_tunnel_context, TUNNEL_NAME, TUNNEL_PREFACE
        from remote_bridge_http_listener import DistributionListener
        with tempfile.TemporaryDirectory() as root:
            context = internal_tunnel_context(root)
            cert = Path(root) / "distribution-tunnel.crt"
            original = cert.read_bytes()
            internal_tunnel_context(root)
            self.assertEqual(cert.read_bytes(), original)
            def handler(connection, address, secure, internal=False):
                connection.sendall(b"OK" if secure and internal else b"HTTP")
            listener = DistributionListener("127.0.0.1", 0, CertificateRegistry(), handler, context)
            listener.start()
            try:
                port = listener._socket.getsockname()[1]
                client = ssl.create_default_context(cafile=str(cert))
                client.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    raw.sendall(TUNNEL_PREFACE)
                    with client.wrap_socket(raw, server_hostname=TUNNEL_NAME) as tls:
                        self.assertEqual(tls.recv(2), b"OK")
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    raw.sendall(b"GET / HTTP/1.0\\r\\n\\r\\n")
                    self.assertEqual(raw.recv(4), b"HTTP")
            finally:
                listener.stop()

class AutomaticTrustTests(unittest.TestCase):
    def test_discovery_and_verified_reconnection(self):
        import ssl
        import hashlib
        from pathlib import Path
        from remote_bridge_http_client import discover_internal_certificate, public_tls_available, DistributionClient
        from remote_bridge_http_tls import CertificateRegistry, internal_tunnel_context, TUNNEL_NAME, TUNNEL_PREFACE
        from remote_bridge_http_listener import DistributionListener
        with tempfile.TemporaryDirectory() as root:
            context = internal_tunnel_context(root)
            listener = DistributionListener("127.0.0.1", 0, CertificateRegistry(),
                lambda connection, address, secure, internal=False: None, context)
            listener.start()
            try:
                port = listener._socket.getsockname()[1]
                self.assertFalse(public_tls_available("127.0.0.1", port))
                pem, fingerprint = discover_internal_certificate("127.0.0.1", port)
                self.assertEqual(fingerprint, hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest())
                trusted = Path(root) / "trusted.crt"
                trusted.write_text(pem, encoding="ascii")
                client = DistributionClient("127.0.0.1", port, "radio", "test", dict, str(trusted))
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    raw.sendall(TUNNEL_PREFACE)
                    with client.context.wrap_socket(raw, server_hostname=TUNNEL_NAME):
                        pass
                with tempfile.TemporaryDirectory() as other:
                    internal_tunnel_context(other)
                    wrong = DistributionClient("127.0.0.1", port, "radio", "test", dict,
                        str(Path(other) / "distribution-tunnel.crt"))
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                        raw.sendall(TUNNEL_PREFACE)
                        with self.assertRaises(ssl.SSLCertVerificationError):
                            wrong.context.wrap_socket(raw, server_hostname=TUNNEL_NAME)
            finally:
                listener.stop()

if __name__ == "__main__":
    unittest.main()
