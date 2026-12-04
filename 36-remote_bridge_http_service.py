"""Independent distribution service composition."""
from pathlib import Path
import json
import logging
import threading
import os
import time
from remote_bridge_http_acme import AcmeWorker, resolve_acme_executable
from remote_bridge_http_listener import DistributionListener
from remote_bridge_http_certwatch import CertificateWatcher
from remote_bridge_http_tls import CertificateRegistry, normalize_host, internal_tunnel_context
from remote_bridge_http_sessions import OriginRegistry
from remote_bridge_http_tunnel import receive_origin
from remote_bridge_http_audience import serve_audience


class PrefixedConnection:
    def __init__(self, connection, prefix):
        self.connection = connection
        self.prefix = prefix

    def recv(self, size):
        if self.prefix:
            result = self.prefix[:size]
            self.prefix = self.prefix[size:]
            return result
        return self.connection.recv(size)

    def __getattr__(self, name):
        return getattr(self.connection, name)


class DistributionService:
    def __init__(self, config, credentials):
        self.credentials = credentials
        self.domains = {normalize_host(host): user for host, user in config.get('domains', {}).items()}
        self.config_path = credentials.path.parent / 'config.json'
        self.domain_stop = threading.Event()
        self.domain_thread = None
        self.registry = OriginRegistry()
        self.certificates = CertificateRegistry()
        entries = list(config.get("certificates", []))
        acme = config.get("acme", {})
        root = Path(acme.get("root") or credentials.path.parent / "acme")
        automatic = [entry for entry in acme.get("entries", []) if entry.get("enabled")]
        for entry in automatic:
            host = normalize_host(entry["host"])
            folder = root / host.replace(":", "_") / "certificates"
            entries = [item for item in entries if normalize_host(item["host"]) != host]
            entries.append({"host": host, "certificate": str(folder / (host + ".crt")),
                            "key": str(folder / (host + ".key"))})
        available = [entry for entry in entries if Path(entry["certificate"]).is_file()
                     and Path(entry["key"]).is_file()]
        self.certificates.replace(available, config.get("default_host"))
        def current_config():
            return json.loads(self.config_path.read_text(encoding="utf-8")).get("distribution", {})
        def acme_config():
            current = current_config().get("acme", {})
            executable = resolve_acme_executable(current.get("executable", ""))
            return (executable, [entry for entry in current.get("entries", [])
                    if entry.get("enabled") and executable],
                    Path(current.get("root") or credentials.path.parent / "acme"))
        def certificate_config():
            current = current_config()
            _, active, folder_root = acme_config()
            hosts = {normalize_host(entry["host"]) for entry in active}
            custom = [entry for entry in current.get("certificates", [])
                      if normalize_host(entry["host"]) not in hosts]
            for host in sorted(hosts):
                folder = folder_root / host.replace(":", "_") / "certificates"
                custom.append(dict(host=host, certificate=str(folder / (host + ".crt")),
                                   key=str(folder / (host + ".key"))))
            return custom, current.get("default_host")
        self.watcher = CertificateWatcher(self.certificates, entries, config.get("default_host"), certificate_config)
        self.acme = AcmeWorker(acme.get("executable", ""), automatic, root, acme_config)
        self.listener = DistributionListener(config.get("host", "0.0.0.0"),
                                             config.get("port", 8000),
                                             self.certificates, self.handle,
                                             internal_tunnel_context(credentials.path.parent))

    def watch_domains(self):
        previous = None
        while not self.domain_stop.is_set():
            try:
                stamp = self.config_path.stat().st_mtime_ns
                if stamp != previous:
                    config = json.loads(self.config_path.read_text(encoding="utf-8"))
                    domains = config.get("distribution", {}).get("domains", {})
                    updated = {normalize_host(host): user for host, user in domains.items()
                               if isinstance(user, str) and user}
                    self.domains = updated
                    previous = stamp
            except Exception:
                logging.getLogger(__name__).exception("Unable to reload distribution domains")
            try:
                path = self.config_path.parent / "distribution-statistics.json"
                temporary = path.with_suffix(".tmp")
                snapshot = self.registry.statistics()
                snapshot["updated"] = time.time()
                temporary.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary, path)
            except Exception:
                logging.getLogger(__name__).exception("Unable to publish distribution statistics")
            self.domain_stop.wait(2)

    def handle(self, connection, address, secure, internal=False):
        if internal:
            receive_origin(connection, secure, self.credentials, self.registry)
            return
        first = connection.recv(1)
        if not first:
            return
        stream = PrefixedConnection(connection, first)
        if first == b"S":
            receive_origin(stream, secure, self.credentials, self.registry)
        else:
            serve_audience(stream, secure, self.registry, domains=self.domains,
                           certificates=self.certificates, public_port=self.listener.port)

    def start(self):
        self.listener.start()
        self.domain_stop.clear()
        self.domain_thread = threading.Thread(target=self.watch_domains, daemon=True)
        self.domain_thread.start()
        self.watcher.start()
        if self.acme:
            self.acme.start()

    def stop(self):
        self.domain_stop.set()
        if self.domain_thread:
            self.domain_thread.join(timeout=3)
        if self.acme:
            self.acme.stop()
        self.watcher.stop()
        self.listener.stop()
        (self.config_path.parent / 'distribution-statistics.json').unlink(missing_ok=True)
