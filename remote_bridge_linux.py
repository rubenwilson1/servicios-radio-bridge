"""Arranque del puente en Linux (systemd). Uso: SRB_STATE_DIR=/var/lib/serviciosradiobridge python3 -m remote_bridge_linux"""
import os
import signal
import sys

os.environ.setdefault("SRB_STATE_DIR", "/var/lib/serviciosradiobridge")
import remote_bridge_service as service


def main():
    bridge = service.RadioBridgeService()
    for name in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, name), lambda *_: bridge.SvcStop())
    bridge.SvcDoRun()
    return 0


if __name__ == "__main__":
    sys.exit(main())
