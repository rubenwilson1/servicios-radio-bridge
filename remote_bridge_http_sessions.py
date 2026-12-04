"""Session and bounded listener queues for reverse HTTP distribution."""
import queue
import threading
import uuid
import time
import sys
from collections import deque


class Audience:
    def __init__(self, mount):
        self.mount = mount
        self.id = uuid.uuid4().hex
        self.audio = queue.Queue(maxsize=80)
        self.closed = threading.Event()
        self._native = False

    def attach(self, hub):
        if hub is not None:
            self.audio = hub.subscribe(80, disconnect_on_overflow=True)
            self._native = True

    def is_closed(self):
        return self.closed.is_set() or (self._native and self.audio.is_closed())

    def close(self):
        self.closed.set()
        if self._native:
            self.audio.close()

    def push(self, chunk):
        if not self.closed.is_set():
            try:
                self.audio.put_nowait(chunk)
            except queue.Full:
                self.close()


class OriginSession:
    def __init__(self, username, frames):
        self.username = username
        self.frames = frames
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.audience = {}
        self.pending = {}
        self.titles = {}
        self.traffic = {}
        self.rate_buckets = {}
        self._audio_hubs = {}
        self.started = time.monotonic()

    def _audio_hub(self, mount):
        if mount not in self._audio_hubs:
            hub = None
            if sys.platform == "win32":
                try:
                    from native_mixer import NativeAudienceHub
                    hub = NativeAudienceHub.open(0)
                except ImportError:
                    pass
            self._audio_hubs[mount] = hub
        return self._audio_hubs[mount]

    def authorize(self, mount, headers, secure, timeout=10, head=False):
        listener = Audience(mount)
        reply = queue.Queue(maxsize=1)
        with self.lock:
            if self.closed.is_set():
                raise ConnectionError("Origin disconnected")
            self.pending[listener.id] = reply
        try:
            self.frames.send_control({"op": "authorize", "id": listener.id,
                                      "mount": mount, "headers": headers,
                                      "secure": secure, "head": head})
            result = reply.get(timeout=timeout)
            if result.get("status") == 200 and not head:
                with self.lock:
                    if self.closed.is_set():
                        raise ConnectionError("Origin disconnected")
                    listener.attach(self._audio_hub(mount))
                    self.audience[listener.id] = listener
                    self.titles.setdefault(mount, result.get('title', ''))
                return result, listener
            return result, None
        finally:
            with self.lock:
                self.pending.pop(listener.id, None)
                admitted = listener.id in self.audience
            if not admitted:
                self.frames.send_control({"op": "release", "id": listener.id})

    def authorization_result(self, message):
        with self.lock:
            reply = self.pending.get(message.get("id"))
            if reply is not None:
                try:
                    reply.put_nowait(message)
                except queue.Full:
                    pass

    def metadata(self, mount, title):
        if isinstance(mount, str) and isinstance(title, str):
            with self.lock:
                self.titles[mount] = title[:4096]

    def title(self, mount):
        with self.lock:
            return self.titles.get(mount, "")

    def broadcast(self, mount, chunk):
        with self.lock:
            self.traffic.setdefault(mount, [0, 0])[0] += len(chunk)
            self._record_rate(mount, 0, len(chunk))
            hub = self._audio_hubs.get(mount)
            if hub is not None:
                hub.publish(chunk)
                return
            listeners = [a for a in self.audience.values() if a.mount == mount]
        for listener in listeners:
            listener.push(chunk)

    def _record_rate(self, mount, direction, size):
        second = int(time.monotonic())
        buckets = self.rate_buckets.setdefault(mount, deque(maxlen=6))
        if not buckets or buckets[-1][0] != second:
            buckets.append([second, 0, 0])
        buckets[-1][direction + 1] += size

    def _rates(self, mount):
        second = int(time.monotonic())
        buckets = [b for b in self.rate_buckets.get(mount, ()) if second - 5 <= b[0] < second]
        return [round(sum(b[i] for b in buckets) * 8 / 5 / 1000, 2) for i in (1, 2)]

    def record_sent(self, mount, size):
        with self.lock:
            self.traffic.setdefault(mount, [0, 0])[1] += size
            self._record_rate(mount, 1, size)

    def statistics(self):
        with self.lock:
            mounts = {mount: 0 for mount in self.traffic}
            for listener in self.audience.values():
                if not listener.is_closed():
                    mounts[listener.mount] = mounts.get(listener.mount, 0) + 1
            return {"username": self.username, "listeners": sum(mounts.values()),
                    "uptime_seconds": time.monotonic() - self.started,
                    "mounts": [{"mount": mount, "listeners": count,
                                "title": self.titles.get(mount, ""),
                                "received_bytes": self.traffic.get(mount, [0, 0])[0],
                                "received_kbps": self._rates(mount)[0],
                                "sent_kbps": self._rates(mount)[1],
                                "sent_bytes": self.traffic.get(mount, [0, 0])[1]}
                               for mount, count in sorted(mounts.items())]}

    def release(self, listener):
        listener.close()
        with self.lock:
            removed = self.audience.pop(listener.id, None)
        if removed is not None and not self.closed.is_set():
            self.frames.send_control({"op": "release", "id": listener.id})

    def close(self):
        with self.lock:
            self.closed.set()
            for listener in self.audience.values():
                listener.close()
            self.audience.clear()
            self._audio_hubs.clear()
            for reply in self.pending.values():
                try:
                    reply.put_nowait({"status": 503})
                except queue.Full:
                    pass


class OriginRegistry:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {}

    def register(self, session):
        with self.lock:
            if session.username in self.sessions:
                raise ValueError("Origin already connected")
            self.sessions[session.username] = session

    def statistics(self):
        with self.lock:
            sessions = list(self.sessions.values())
        origins = [session.statistics() for session in sessions if not session.closed.is_set()]
        return {"origins": origins, "listeners": sum(item["listeners"] for item in origins)}

    def get(self, username):
        with self.lock:
            return self.sessions.get(username)

    def remove(self, session):
        with self.lock:
            if self.sessions.get(session.username) is session:
                del self.sessions[session.username]
        session.close()
