"""Origin side of the reverse distribution protocol."""
import base64
import threading
import queue


class OriginMountFeed:
    def __init__(self, frames, mounts):
        self.frames = frames
        self.mounts = mounts
        self.reservations = {}
        self.lock = threading.RLock()
        self.closed = False
        self.titles = {}

    def control(self, message):
        op = message.get("op")
        ident = message.get("id")
        if not isinstance(ident, str) or len(ident) != 32:
            raise ValueError("Invalid listener identifier")
        if op == "release":
            self.release(ident)
            return
        if op != "authorize":
            raise ValueError("Unknown origin operation")
        mount = self.mounts().get(message.get("mount"))
        status = 404
        response = {"op": "authorization_result", "id": ident}
        if mount is not None:
            headers = message.get("headers", {})
            user = pwd = None
            try:
                scheme, encoded = headers.get("authorization", "").split(" ", 1)
                if scheme.lower() == "basic":
                    user, pwd = base64.b64decode(encoded, validate=True).decode("utf-8").split(":", 1)
            except (ValueError, UnicodeError):
                pass
            with self.lock:
                if self.closed:
                    status = 503
                elif ident in self.reservations:
                    status = 409
                else:
                    probe = message.get("head") is True
                    if probe:
                        status = (403 if not message.get("secure") else 401) if mount.http_auth_enabled and (not message.get("secure") or not mount.check_listener_credentials(user, pwd)) else 200
                    else:
                        status = mount.reserve_remote_listener(ident, user, pwd, message.get("secure") is True)
                    if status == 200:
                        if not probe:
                            self.reservations[ident] = mount
                        response.update(content_type=mount.content_type, name=mount.name,
                                        genre=mount.genre, bitrate=mount.bitrate,
                                        title=mount.title)
        response["status"] = status
        self.frames.send_control(response)

    def release(self, ident):
        with self.lock:
            mount = self.reservations.pop(ident, None)
            if mount is not None:
                mount.release_remote_listener(ident)

    def publish(self, mount, chunk):
        with self.lock:
            active = not self.closed and any(m is mount for m in self.reservations.values())
        if active:
            title = mount.title
            if self.titles.get(mount.mount) != title:
                self.frames.send_control({"op": "metadata", "mount": mount.mount, "title": title})
                self.titles[mount.mount] = title
            self.frames.send_audio(mount.mount, chunk)

    def close(self):
        with self.lock:
            self.closed = True
            for ident in list(self.reservations):
                self.release(ident)
