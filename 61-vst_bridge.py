"""Cliente de transporte para un host VST externo. No carga DLL en el proceso de emisión."""
import logging
import sys
import os
import struct
import subprocess
import threading
import queue
import logging
import numpy as np
from native_mixer import vst_pipe_exchange

HEADER = struct.Struct("<4sII")
MAX_FRAMES = 8192

class VSTBridge:
    def __init__(self, executable, plugin, rate=44100, timeout=0.1):
        self.executable = executable
        self.plugin = plugin
        self.rate = rate
        self.timeout = timeout
        self.process = None
        self.requests = queue.Queue(maxsize=1)
        self.responses = queue.Queue(maxsize=1)
        self.failed = False
        self.last_error = ""
        self.lock = threading.Lock()
        self.pending = False
        self.missed = 0
        self.stderr_tail = []

    def start(self):
        if self.process is not None:
            raise RuntimeError("Puente ya iniciado")
        self.process = subprocess.Popen(
            [self.executable, self.plugin, str(self.rate)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stderr(self):
        try:
            for line in iter(self.process.stderr.readline, b""):
                self.stderr_tail.append(line.decode("utf-8", errors="replace").strip())
                del self.stderr_tail[:-20]
        except (OSError, ValueError):
            pass

    @staticmethod
    def _read_exact(pipe, size):
        result = bytearray()
        while len(result) < size:
            block = pipe.read(size-len(result))
            if not block:
                raise EOFError("Puente desconectado")
            result.extend(block)
        return result

    def _worker(self):
        try:
            with vst_pipe_exchange(self.process) as exchange:
                while not self.failed:
                    block = self.requests.get()
                    if block is None:
                        return
                    result = exchange(block) if exchange is not None else self._exchange_python(block)
                    self.responses.put_nowait(result)
        except Exception as exc:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            self.last_error = str(exc)
            self.failed = True
            try:
                self.responses.put_nowait(None)
            except queue.Full:
                pass

    def _exchange_python(self, block):
        payload = HEADER.pack(b"VST1", len(block), 2) + block.tobytes()
        view = memoryview(payload)
        while view:
            n = self.process.stdin.write(view)
            if not n:
                raise EOFError("Puente desconectado")
            view = view[n:]
        magic, frames, channels = HEADER.unpack(self._read_exact(self.process.stdout, HEADER.size))
        if magic != b"VST1" or frames != len(block) or channels != 2:
            raise ValueError("Respuesta VST inválida")
        data = self._read_exact(self.process.stdout, frames*channels*4)
        result = np.frombuffer(data, dtype="<f4").reshape(frames, channels).copy()
        if not np.isfinite(result).all():
            raise ValueError("Audio VST inválido")
        return result

    def process_block(self, audio):
        """Bypass ante error. Llamar desde trabajador DSP, no callback de dispositivo."""
        if self.failed:
            return audio
        if self.process is None or self.process.poll() is not None:
            self.last_error = "El proceso del puente no está activo"
            self.close()
            return audio
        block = np.ascontiguousarray(audio, dtype="<f4")
        if block.ndim != 2 or block.shape[1] != 2 or not 0 < len(block) <= MAX_FRAMES:
            return audio
        if not self.lock.acquire(blocking=False):
            return audio
        try:
            if self.pending:
                try:
                    stale = self.responses.get_nowait()
                except queue.Empty:
                    self.missed += 1
                    if self.missed >= 20:
                        self.last_error = "Puente VST sin respuesta sostenida"
                        self.close()
                    return audio
                self.pending = False
                if stale is None:
                    self.close()
                    return audio
            self.requests.put_nowait(block)
            self.pending = True
            result = self.responses.get(timeout=self.timeout)
            self.pending = False
            if result is None:
                self.close()
                return audio
            self.missed = 0
            return result
        except queue.Empty:
            self.missed += 1
            if self.timeout >= 1 or self.missed >= 20:
                self.last_error = "Tiempo de espera VST agotado"
                self.close()
            return audio
        except queue.Full:
            return audio
        finally:
            self.lock.release()

    def close(self):
        self.failed = True
        if self.last_error:
            logging.getLogger(__name__).warning("VST %s: %s; %s", self.plugin, self.last_error, " | ".join(self.stderr_tail))
        try:
            self.requests.put_nowait(None)
        except queue.Full:
            pass
        if self.process is not None:
            try:
                self.process.kill()
            except OSError:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass

def bridge_path(base, bits):
    if bits not in (32, 64):
        raise ValueError("Arquitectura no compatible")
    return os.path.join(base, "VSTBridge%d.exe" % bits)
