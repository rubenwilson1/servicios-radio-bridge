import ssl
import threading
import unittest
from unittest.mock import Mock, patch
from remote_bridge_client import context_for_pin, connect_bridge, InnerTLS

class BridgeClientTests(unittest.TestCase):
    def test_ca_validation(self):
        context, pin = context_for_pin("")
        self.assertIsNone(pin)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_cancel_before_connect(self):
        stop = threading.Event()
        stop.set()
        with patch("remote_bridge_client.socket.create_connection") as connect:
            with self.assertRaises(ConnectionAbortedError):
                connect_bridge("example.com", 8766, room="a"*16,
                               role="send", username="radio", password="secret",
                               stop_event=stop)
            connect.assert_not_called()

    def test_missing_password(self):
        with patch("remote_bridge_client.socket.create_connection") as connect:
            with self.assertRaises(ValueError):
                connect_bridge("example.com", 8766, room="a"*16,
                               role="send", username="radio")
            connect.assert_not_called()

    def test_invalid_pin_closes_tunnel(self):
        tunnel = Mock()
        with self.assertRaises(ValueError):
            InnerTLS(tunnel, None, fingerprint="invalid")
        tunnel.close.assert_called_once()

if __name__ == "__main__":
    unittest.main()
