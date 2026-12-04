"""Reload replaced certificate files without restarting distribution."""
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class CertificateWatcher:
    def __init__(self, registry, entries, default_host=None, config_provider=None):
        self.registry = registry
        self.entries = list(entries)
        self.default_host = default_host
        self.config_provider = config_provider
        self.stop_event = threading.Event()
        self.thread = None

    def fingerprint(self, entries):
        result = []
        for entry in entries:
            for field in ("certificate", "key"):
                path = Path(entry[field])
                stat = path.stat()
                result.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(result)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        previous = None
        while not self.stop_event.is_set():
            try:
                entries, default_host = self.config_provider() if self.config_provider else (self.entries, self.default_host)
                available = [entry for entry in entries if Path(entry['certificate']).is_file() and Path(entry['key']).is_file()]
                current = (default_host, tuple(entry['host'] for entry in available), self.fingerprint(available))
                if current != previous:
                    self.registry.replace(available, default_host)
                    previous = current
                    log.info("Distribution TLS certificates reloaded")
            except Exception:
                log.warning("Certificate reload failed; retaining previous TLS contexts", exc_info=True)
            self.stop_event.wait(30)

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
