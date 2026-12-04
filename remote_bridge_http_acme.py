"""Scheduled ACME operations using an explicitly configured lego client."""
import logging
import sys


import threading
import subprocess
import ipaddress
import re
from pathlib import Path
from remote_bridge_http_tls import normalize_host

log = logging.getLogger(__name__)


def resolve_acme_executable(configured=""):
    if configured and Path(configured).is_file():
        return str(Path(configured).resolve())
    bundled = Path(sys.executable).parent.parent / "acme" / "lego.exe"
    return str(bundled) if bundled.is_file() else ""


class AcmeWorker:
    def __init__(self, executable, entries, root, config_provider=None):
        self.executable = str(executable)
        self.entries = list(entries)
        self.root = Path(root)
        self.config_provider = config_provider
        self.stopping = threading.Event()
        self.thread = None

    def renew(self, entry):
        if not entry.get("accept_tos") or not entry.get("email"):
            raise ValueError("ACME requires email and explicit terms acceptance")
        host = normalize_host(entry["host"])
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
                raise ValueError("Invalid ACME domain")
        folder = self.root / host.replace(":", "_")
        folder.mkdir(parents=True, exist_ok=True)
        args = [self.executable, "--path", str(folder), "--email", entry["email"],
                "--domains", host, "--accept-tos", "--http"]
        if is_ip:
            # Requires an ACME client supporting IP identifiers and short-lived profiles.
            args.extend(["--profile", "shortlived"])
        cert = folder / "certificates" / (host + ".crt")
        args.extend(["renew", "--days", "2" if is_ip else "30"] if cert.exists() else ["run"])
        import time
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            deadline = time.monotonic() + 600
            while True:
                if self.stopping.is_set() or time.monotonic() >= deadline:
                    proc.kill()
                    proc.communicate()
                    if self.stopping.is_set():
                        return
                    raise TimeoutError("ACME operation timed out")
                try:
                    _, stderr = proc.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if proc.returncode:
                raise RuntimeError(stderr.decode("utf-8", errors="replace")[-2000:])

    def run(self):
        previous = None
        while not self.stopping.is_set():
            try:
                if self.config_provider:
                    executable, entries, root = self.config_provider()
                    self.executable, self.entries, self.root = executable, entries, Path(root)
                current = repr((self.executable, self.entries, self.root))
            except Exception:
                log.exception('Unable to reload ACME configuration')
                self.stopping.wait(30)
                continue
            if current == previous:
                self.stopping.wait(30)
                continue
            previous = current
            for entry in self.entries:
                if self.stopping.is_set():
                    return
                if entry.get("enabled"):
                    try:
                        self.renew(entry)
                    except Exception:
                        log.exception("ACME operation failed for %s", entry.get("host"))
            for _ in range(720):
                if self.stopping.wait(30):
                    return
                if self.config_provider:
                    try:
                        executable, entries, root = self.config_provider()
                        if repr((executable, entries, Path(root))) != previous:
                            break
                    except Exception:
                        break
            previous = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=2)
