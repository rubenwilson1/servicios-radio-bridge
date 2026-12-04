"""Standalone bridge: pairs outbound tunnels without decoding audio.
Both endpoints must establish end-to-end TLS over the paired byte stream.
"""
import asyncio
import json
import argparse
import hmac
import logging
import os
import ssl
import socket
import re
import time
import uuid
import remote_ip_block

LOG = logging.getLogger(__name__)

class Bridge:
    def __init__(self, token, authorize=None, authorize_user=None):
        if not token and authorize is None and authorize_user is None:
            raise ValueError("Se requiere autenticación del puente")
        self.token = (token or "").encode()
        self.authorize = authorize or (lambda candidate: bool(self.token) and hmac.compare_digest(candidate, self.token))
        self.authorize_user = authorize_user
        self.pending = {}
        self.active = {}
        self.active_writers = {}
        self.total_bytes = 0

    def disconnect(self, ident):
        for writer in self.active_writers.get(ident, ()):
            writer.close()

    def snapshot(self):
        return {'connections': [dict(item) for item in self.active.values()], 'pending': len(self.pending), 'total_bytes': self.total_bytes}

    async def handle(self, reader, writer):
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                for option, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPALIVE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
                    if hasattr(socket, option):
                        try:
                            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
                        except OSError:
                            pass
                if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(sock, "ioctl"):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 10000))
            except OSError:
                LOG.debug("No se pudo configurar keepalive TCP")
        key = None
        entry = None
        paired = False
        peer_ip = (writer.get_extra_info("peername") or ("",))[0]
        if remote_ip_block.is_blocked(peer_ip):
            writer.close()
            return
        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            request = json.loads(line)
            name, password = request.get("user"), request.get("password")
            if not isinstance(name, str) or not isinstance(password, str) or not self.authorize_user:
                return
            if not await asyncio.to_thread(self.authorize_user, name, password):
                remote_ip_block.record_failure(peer_ip)
                return
            room, role = request["room"].encode("ascii"), request["role"].encode("ascii")
            if not re.fullmatch(rb"[A-Za-z0-9_-]{16,128}", room) or role not in (b"send", b"receive"):
                return
            key = (room, role)
            opposite = (room, b"receive" if role == b"send" else b"send")
            peer = self.pending.pop(opposite, None)
            if peer:
                paired = True
                connection_id = uuid.uuid4().hex
                stats = {'id': connection_id, 'started': time.time(), 'sent_bytes': 0, 'received_bytes': 0}
                self.active[connection_id] = stats
                other_reader, other_writer, done, ready = peer
                ready.set_result(None)
                self.active_writers[connection_id] = (writer, other_writer)
                try:
                    for target in (writer, other_writer):
                        target.write(b"OK\n")
                        await target.drain()
                    async def pump(source, target, counter):
                        while True:
                            block = await source.read(65536)
                            if not block:
                                return
                            target.write(block)
                            stats[counter] += len(block)
                            self.total_bytes += len(block)
                            await asyncio.wait_for(target.drain(), 30)
                    tasks = [asyncio.create_task(pump(reader, other_writer, 'sent_bytes' if role == b'send' else 'received_bytes')),
                             asyncio.create_task(pump(other_reader, writer, 'received_bytes' if role == b'send' else 'sent_bytes'))]
                    try:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    self.active.pop(connection_id, None)
                    self.active_writers.pop(connection_id, None)
                    other_writer.close()
                    if not done.done():
                        done.set_result(None)
            else:
                if key in self.pending or len(self.pending) >= 1024:
                    return
                done = asyncio.get_running_loop().create_future()
                ready = asyncio.get_running_loop().create_future()
                entry = (reader, writer, done, ready)
                self.pending[key] = entry
                while not ready.done():
                    if reader.at_eof() or writer.is_closing():
                        return
                    await asyncio.wait((ready,), timeout=0.25)
                await asyncio.shield(done)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, asyncio.TimeoutError):
            LOG.info("Túnel cerrado")
        finally:
            if key is not None and self.pending.get(key) is entry:
                self.pending.pop(key, None)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

async def run(args):
    if os.environ.get("SRB_BRIDGE_NATIVE") == "1":
        from remote_bridge_native import serve_native
        serve_native(args)
        return
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert, args.key)
    from remote_bridge_credentials import Credentials
    credentials = Credentials(args.credentials_dir)
    bridge = Bridge("", authorize_user=credentials.authorize_user)
    server = await asyncio.start_server(bridge.handle, args.host, args.port,
                                        ssl=context, limit=4096, ssl_handshake_timeout=10)
    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Puente de audio remoto SRB")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--credentials-dir", default=os.environ.get("SRB_BRIDGE_CREDENTIALS_DIR", os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    asyncio.run(run(parser.parse_args()))
