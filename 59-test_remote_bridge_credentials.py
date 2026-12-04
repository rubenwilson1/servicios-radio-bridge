import tempfile
import unittest
from pathlib import Path
from remote_bridge_credentials import Credentials

class BridgeCredentialTests(unittest.TestCase):
    def test_persistence_and_revocation(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "nested"
            Credentials(path).put_user("radio", " contraseña ")
            reopened = Credentials(path)
            self.assertTrue(reopened.authorize_user("radio", " contraseña "))
            self.assertFalse(reopened.authorize_user("radio", "contraseña"))
            reopened.set_enabled("radio", False)
            self.assertFalse(Credentials(path).authorize_user("radio", " contraseña "))

    def test_legacy_token(self):
        with tempfile.TemporaryDirectory() as root:
            token = Credentials(root).create("legacy")
            self.assertTrue(Credentials(root).authorize(token))
            self.assertTrue(Credentials(root).authorize(token.encode()))
            self.assertFalse(Credentials(root).authorize(None))

    def test_invalid_hash(self):
        with tempfile.TemporaryDirectory() as root:
            store = Credentials(root)
            store.save({"radio": {"enabled": True, "salt": "bad", "password_digest": "bad"}})
            self.assertFalse(store.authorize_user("radio", "password"))

if __name__ == "__main__":
    unittest.main()
