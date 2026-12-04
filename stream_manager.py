import logging
import sys
from collections import deque
from contextlib import nullcontext
import subprocess
import threading
import time
import queue
import logging
from player import find_ffmpeg
import numpy as np
from native_mixer import relay_silence, RelayPacer, relay_fade_inplace, NativeRelayBuffer, NativeBlockingOutput, stop_ffmpeg
import sounddevice as sd

class PersistentURLStreamManager:
    def __init__(self, bus, state_callback):
        self.bus = bus
        self.state_callback = state_callback
        self.stop_event = threading.Event()
        self.thread = None
        self._pacer = None
        self.process = None
        self.stream_title = ""
        self.ready = threading.Event()
        self.detector = None
        self.tone_callback = None
        self.connection_callback = None
        self.local_break = threading.Event()
        self.connection_detector = None
        self.connection_timeout = 300
        self.external_connection = False
        self.external_disconnect = False
        self.external_connection_ready = threading.Event()
        self.silence_enabled = False
        self.silence_threshold = -45
        self.silence_seconds = 5
        self.latency_ms = 600
        self._fade_frames = 0
        self._fade_total = 0
        self._fade_requested = threading.Event()

    def start_stream(self, url, device):
        if self.thread and self.thread.is_alive():
            return False
        self.stop_event.clear()
        self._fade_requested.clear()
        self._fade_frames = self._fade_total = 0
        self.local_break.clear()
        if self.detector:
            self.detector.reset()
        self.thread = threading.Thread(target=self._run, args=(url, device), daemon=True)
        self.thread.start()
        return True

    def stop_stream(self, fade_seconds=0):
        if fade_seconds > 0 and self.thread and self.thread.is_alive() and self.ready.is_set() and not self.local_break.is_set() and not self.stop_event.is_set():
            if not self._fade_requested.is_set():
                self._fade_frames = self._fade_total = max(1, int(fade_seconds * 44100))
                self._fade_requested.set()
            return
        self.stop_event.set()
        pacer = self._pacer
        if pacer is not None:
            pacer.stop()
        self.ready.set()
        process = self.process
        if process is not None:
            try:
                stop_ffmpeg(process, timeout=None)
            except OSError:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                pass

    def shutdown(self):
        self.stop_stream()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=7)
            if self.thread.is_alive():
                logging.warning('Retransmisión: hilo pendiente al cerrar')

    def _run(self, url, device):
        latency_ms = self.latency_ms if self.latency_ms in (300, 600, 2000) else 600
        block_frames = 2205
        block_bytes = block_frames * 8
        block_ms = 50
        target_blocks = max(1, latency_ms // block_ms)
        bus_limit_frames = max(block_frames, int(44100 * min(latency_ms, 100) / 1000))
        pacer = self._pacer = RelayPacer(self.stop_event)
        waiting = self.connection_detector is not None
        deadline = time.monotonic() + self.connection_timeout
        if waiting:
            self.connection_detector.reset()
        fast_probe = True
        first_attempt = True
        while not self.stop_event.is_set():
            if waiting and time.monotonic() >= deadline:
                break
            if not first_attempt:
                self.state_callback("backup")
            first_attempt = False
            proc = None
            native_blocks = None
            reader_thread = None
            started = time.monotonic()
            decoded = False
            try:
                probe = ["-probesize", "8192", "-analyzeduration", "150000", "-fpsprobesize", "0"] if fast_probe else []
                proc = subprocess.Popen([find_ffmpeg() or "ffmpeg", "-nostdin", "-loglevel", "info", "-rw_timeout", "5000000", *probe, "-i", url, "-vn", "-f", "f32le", "-ac", "2", "-ar", "44100", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.process = proc
                if self.stop_event.is_set():
                    break
                def read_metadata(p=proc):
                    for raw in iter(p.stderr.readline, b""):
                        line = raw.decode("utf-8", errors="replace").strip()
                        if self.process is p and "StreamTitle=" in line:
                            title = line.split("StreamTitle=", 1)[1].strip()
                            self.stream_title = title.strip("\"\'; ")
                        elif self.process is p and "icy-title" in line.lower() and ":" in line:
                            self.stream_title = line.split(":", 1)[1].strip()
                threading.Thread(target=read_metadata, daemon=True).start()
                if self.detector:
                    self.detector.reset()
                if waiting and self.connection_detector:
                    self.connection_detector.reset()
                if sys.platform == "win32":
                    try:
                        native_blocks = NativeRelayBuffer(block_frames, target_blocks + 2)
                    except (RuntimeError, AttributeError, MemoryError):
                        pass
                blocks = native_blocks if native_blocks is not None else queue.Queue(maxsize=target_blocks + 2)

                def reader(p=proc, q=blocks, native=native_blocks is not None):
                    try:
                        if native and q.feed_pipe(p.stdout):
                            return
                        if native:
                            audio = np.empty((block_frames, 2), dtype=np.float32)
                            pcm_bytes = memoryview(audio).cast("B")
                        while not self.stop_event.is_set():
                            if native:
                                if p.stdout.readinto(pcm_bytes) != block_bytes:
                                    break
                            else:
                                audio = p.stdout.read(block_bytes)
                                if len(audio) != block_bytes:
                                    break
                            while not self.stop_event.is_set() and p.poll() is None:
                                try:
                                    q.put(audio, timeout=.2)
                                    break
                                except queue.Full:
                                    pass
                                except EOFError:
                                    return

                    except OSError:
                        if not self.stop_event.is_set():
                            logging.exception("Error leyendo PCM de la retransmisión")

                reader_thread = threading.Thread(target=reader, daemon=True)
                reader_thread.start()
                initial = deque()
                startup_deadline = time.monotonic() + (8 if fast_probe else 15)
                # Shorter initial wait; retain the configured steady-state queue capacity.
                startup_blocks = min(target_blocks, 4) if fast_probe and latency_ms <= 600 else target_blocks
                for _ in range(startup_blocks):
                    while not self.stop_event.is_set():
                        remaining = startup_deadline - time.monotonic()
                        if remaining <= 0 or (proc.poll() is not None and blocks.empty()):
                            raise queue.Empty
                        try:
                            initial.append(blocks.get(timeout=min(.2, remaining)))
                            break
                        except queue.Empty:
                            continue
                    if self.stop_event.is_set():
                        break
                if self.stop_event.is_set():
                    break
                decoded = True
                logging.info("Retransmisión: búfer inicial listo en %.2f s (análisis %s)", time.monotonic() - started, "rápido" if fast_probe else "normal")
                silent = False
                quiet_frames = 0
                self.ready.clear()
                if not waiting:
                    self.state_callback("live")
                if (not waiting and not self.ready.wait(5)) or self.stop_event.is_set():
                    raise RuntimeError("Retransmisión cancelada")
                with (nullcontext(None) if device == -2 else sd.OutputStream(device=device if device >= 0 else None, samplerate=44100, channels=2, dtype="float32", latency="low")) as output:
                    native_output = NativeBlockingOutput.open(sd, output, 2) if output is not None else None
                    pacer.reset()
                    while not self.stop_event.is_set():
                        data = initial.popleft() if initial else blocks.get(timeout=5)
                        audio = data if native_blocks is not None else np.frombuffer(data, dtype="<f4").reshape(-1, 2).copy()
                        external_feed = getattr(self, "external_tone_feed", None)
                        if external_feed:
                            external_feed(audio, 44100)
                        if waiting:
                            if time.monotonic() >= deadline:
                                self.stop_event.set()
                                break
                            if not (self.external_connection_ready.is_set() if self.external_connection else self.connection_detector.process_chunk(audio)):
                                pacer.wait(len(audio), 2)
                                continue
                            waiting = False
                            if self.connection_callback:
                                self.connection_callback()
                            self.ready.clear()
                            self.state_callback("live")
                            if not self.ready.wait(5):
                                raise RuntimeError("Conexión cancelada")
                            pacer.reset()
                            continue
                        detector = self.detector
                        if detector and not self.external_disconnect and detector.process_chunk(audio) and self.tone_callback:
                            self.tone_callback()
                        if self.silence_enabled and not self.local_break.is_set():
                            was_silent = silent
                            silent, quiet_frames = relay_silence(
                                audio, 10 ** (self.silence_threshold / 10),
                                self.silence_seconds * 44100, silent, quiet_frames,
                            )
                            if silent and not was_silent:
                                self.bus.clear_source("relay")
                                self.state_callback("silence")
                            elif was_silent and not silent:
                                self.ready.clear()
                                self.state_callback("live")
                                if not self.ready.wait(5) or self.stop_event.is_set():
                                    raise RuntimeError("Recuperación cancelada")
                                pacer.reset()
                        if silent:
                            pacer.wait(len(audio), 0)
                            continue
                        fading = self._fade_requested.is_set()
                        if fading:
                            remaining = self._fade_frames
                            relay_fade_inplace(audio, remaining, self._fade_total)
                            self._fade_frames = max(0, remaining - len(audio))
                        if not self.local_break.is_set():
                            if device == -2 and hasattr(self.bus, "source_buffer_frames"):
                                while self.bus.source_buffer_frames("relay") >= bus_limit_frames and not self.stop_event.is_set() and not self.local_break.is_set():
                                    self.stop_event.wait(.01)
                            if not self.stop_event.is_set() and not self.local_break.is_set():
                                self.bus.submit_audio("relay", audio, 44100)
                        if output is not None and not self.local_break.is_set():
                            if native_output is not None:
                                native_output.write(audio)
                            else:
                                output.write(audio)
                        elif device != -2 or self.local_break.is_set() or not hasattr(self.bus, "source_buffer_frames"):
                            pacer.wait(len(audio), 1)
                        else:
                            pacer.reset()
                        if fading and self._fade_frames == 0:
                            if device == -2 and hasattr(self.bus, "source_buffer_frames"):
                                drain_deadline = time.monotonic() + 1.0
                                while self.bus.source_buffer_frames("relay") > 0 and time.monotonic() < drain_deadline and not self.stop_event.is_set():
                                    self.stop_event.wait(.01)
                            self.stop_event.set()
                            break
            except queue.Empty:
                if not self.stop_event.is_set():
                    logging.warning("Retransmisión sin datos durante 5 segundos; reconectando")
                    if decoded and not waiting:
                        self.state_callback("silence")
                    if not decoded:
                        fast_probe = False
                if self._fade_requested.is_set():
                    self.stop_event.set()
            except Exception:
                logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                logging.exception("Error en retransmisión o detector de tonos tras %.2f s", time.monotonic() - started)
                if self._fade_requested.is_set():
                    self.stop_event.set()
                if not decoded and fast_probe:
                    fast_probe = False
                    logging.info("Retransmisión: reintento con análisis normal de formato")
            finally:
                if native_blocks is not None:
                    native_blocks.close()
                self.bus.clear_source("relay")
                if proc:
                    try:
                        stop_ffmpeg(proc)
                    except Exception:
                        logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                        pass
                if reader_thread is not None:
                    reader_thread.join(timeout=.2)
                self.process = None
            self.stop_event.wait(1)
        self._pacer = None
        self.state_callback("stopped")
