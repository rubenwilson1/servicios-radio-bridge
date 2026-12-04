import logging
import sys
import os
import datetime
import threading
from collections import deque
import numpy as np
import soundfile as sf
from native_mixer import NativeAudioQueue, NativeRecordingQueue, NativeRecordingWriter, input_stereo_gain

class LocalRecorder:
    def __init__(self, sample_rate=44100):
        self.sample_rate = sample_rate
        self.is_recording = False
        self.output_dir = os.path.join(os.environ.get("SRB_PROFILE_DIR", os.path.expanduser("~")), "RadioRecordings")
        self.format = "MP3"         # "WAV" o "MP3"
        self.bitrate = 192          # 64, 128, 192, 256, 320 kbps
        self.split_enabled = False
        self.split_interval_minutes = 60
        self.current_file = None
        self._soundfile = None
        self._native_writer = None
        self._lock = threading.Lock()
        self._frames_written = 0
        self._batch = np.empty((8192, 2), dtype=np.float32)
        self._batch_frames = 0
        self._ready = threading.Condition(self._lock)
        self._pending = deque()
        self._pending_frames = 0
        self._worker = None
        self._control = threading.RLock()
        self._dropped_frames = 0

    def _flush_batch(self):
        if self._native_writer is not None:
            self._native_writer.flush()
        elif self._soundfile is not None and self._batch_frames:
            self._soundfile.write(self._batch[:self._batch_frames])
            self._batch_frames = 0

    def start_recording(self, rec_format=None, rec_bitrate=None):
        with self._control:
            self.stop_recording()
            result = self._open_recording(rec_format, rec_bitrate)
            if result[0]:
                self._pending = NativeRecordingQueue.open()
                if self._pending is None:
                    try:
                        self._pending = NativeAudioQueue()
                    except (RuntimeError, MemoryError, AttributeError):
                        self._pending = deque()
                self._pending_frames = 0
                self._dropped_frames = 0
                self._worker = threading.Thread(target=self._writer_loop, daemon=True, name='LocalRecorderWriter')
                with self._lock:
                    self.is_recording = True
                self._worker.start()
            return result

    def _open_recording(self, rec_format=None, rec_bitrate=None):
        if rec_format:
            self.format = "MP3" if "MP3" in rec_format.upper() else "WAV"
        if rec_bitrate:
            self.bitrate = int(rec_bitrate)

        try:
            os.makedirs(self.output_dir, exist_ok=True)
            ext = "mp3" if self.format == "MP3" else "wav"
            timestamp = datetime.datetime.now().strftime(f"emision_%Y%m%d_%H%M%S_%f.{ext}")
            self.current_file = os.path.join(self.output_dir, timestamp)

            if self.format == "MP3":
                try:
                    self._soundfile = sf.SoundFile(
                        self.current_file,
                        mode='w',
                        samplerate=self.sample_rate,
                        channels=2,
                        format='MP3'
                    )
                except Exception:
                    logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
                    # Si la versión de libsndfile del sistema no tiene códec MP3 de escritura, recurre a WAV
                    self.format = "WAV"
                    self.current_file = self.current_file.rsplit('.', 1)[0] + ".wav"
                    self._soundfile = sf.SoundFile(
                        self.current_file,
                        mode='w',
                        samplerate=self.sample_rate,
                        channels=2,
                        format='WAV',
                        subtype='PCM_16'
                    )
            else:
                self._soundfile = sf.SoundFile(
                    self.current_file,
                    mode='w',
                    samplerate=self.sample_rate,
                    channels=2,
                    format='WAV',
                    subtype='PCM_16'
                )

            self._native_writer = NativeRecordingWriter.open(sf, self._soundfile)
            self._frames_written = 0
            self._batch_frames = 0
            info = f"{self.format} (bitrate automático)" if self.format == "MP3" else "WAV (PCM 16-bit)"
            return True, self.current_file, info
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            self.is_recording = False
            return False, str(e), self.format

    def write_audio(self, audio_chunk):
        if not self.is_recording:
            return
        try:
            data = np.asarray(audio_chunk, dtype=np.float32)
            if data.ndim not in (1, 2) or not data.size:
                return
            data = np.require(data, requirements=["C", "A"])
            stereo = input_stereo_gain(data, 1.0)
            if stereo is None:
                if data.ndim == 1:
                    stereo = np.column_stack((data, data))
                elif data.shape[1] == 1:
                    stereo = np.repeat(data, 2, axis=1)
                else:
                    stereo = data[:, :2]
            with self._ready:
                if not self.is_recording:
                    return
                limit = max(1, int(self.sample_rate * 5))
                if isinstance(self._pending, NativeRecordingQueue):
                    self._pending.push(stereo, limit)
                    return
                frames = len(stereo)
                if self._pending_frames + frames > limit:
                    self._dropped_frames += frames
                    return
                try:
                    if isinstance(self._pending, NativeAudioQueue):
                        self._pending.append(stereo)
                    else:
                        self._pending.append(stereo.copy(order="C"))
                except MemoryError:
                    self._dropped_frames += frames
                    return
                self._pending_frames += frames
                self._ready.notify()
        except Exception:
            logging.getLogger(__name__).exception("Error preparando audio para grabación")

    def _close_file(self):
        if self._soundfile is not None:
            try:
                self._flush_batch()
                self._soundfile.flush()
            finally:
                try:
                    self._soundfile.close()
                finally:
                    self._soundfile = None
                    self._native_writer = None

    def _rotate_file(self):
        self._close_file()
        result = self._open_recording(self.format, self.bitrate)
        if not result[0]:
            raise OSError(result[1])

    def _read_pending(self, pending):
        if isinstance(pending, NativeRecordingQueue):
            return pending.read()
        with self._ready:
            self._ready.wait_for(lambda: self._pending_frames or not self.is_recording)
            if not self._pending_frames:
                return None, 0
            if isinstance(pending, NativeAudioQueue):
                data = pending.read_reusable(min(self._pending_frames, len(self._batch)))
            else:
                data = pending.popleft()
            self._pending_frames -= len(data)
            dropped = self._dropped_frames
            self._dropped_frames = 0
            return data, dropped

    def _writer_loop(self):
        logger = logging.getLogger(__name__)
        pending = self._pending
        try:
            while True:
                data, dropped = self._read_pending(pending)
                if dropped:
                    logger.warning("Búfer de grabación local desbordado: %s muestras perdidas", dropped)
                if data is None or not len(data):
                    break
                pos = 0
                while pos < len(data):
                    limit = max(1, int(self.split_interval_minutes * 60 * self.sample_rate)) if self.split_enabled else None
                    if self._native_writer is not None:
                        written = self._native_writer.write(data, pos, limit)
                        if written:
                            self._frames_written += written
                            pos += written
                            continue
                        self._rotate_file()
                        continue
                    if limit is not None and self._frames_written >= limit:
                        self._rotate_file()
                        continue
                    n = min(len(data) - pos, len(self._batch) - self._batch_frames)
                    if limit is not None:
                        n = min(n, limit - self._frames_written)
                    if self._batch_frames == 0 and n == len(self._batch):
                        self._soundfile.write(data[pos:pos+n])
                        self._frames_written += n
                        pos += n
                        continue
                    self._batch[self._batch_frames:self._batch_frames + n] = data[pos:pos + n]
                    self._batch_frames += n
                    self._frames_written += n
                    pos += n
                    if self._batch_frames == len(self._batch):
                        self._flush_batch()
        except Exception:
            logger.exception("Error escribiendo grabación local")
        finally:
            with self._lock:
                self.is_recording = False
                dropped = self._dropped_frames
                self._dropped_frames = 0
            if isinstance(pending, NativeRecordingQueue):
                pending.close()
                dropped += pending.take_drops()
            if dropped:
                logger.warning("Búfer de grabación local desbordado: %s muestras perdidas", dropped)
            try:
                self._close_file()
            except Exception:
                logger.exception("Error cerrando grabación local")

    def stop_recording(self):
        with self._control:
            with self._ready:
                self.is_recording = False
                worker = self._worker
                if isinstance(self._pending, NativeRecordingQueue):
                    self._pending.close()
                else:
                    self._ready.notify()
            if worker is not None:
                worker.join()
                self._worker = None
            saved = self.current_file
            self.current_file = None
            return saved

# Alias de compatibilidad
BroadcastRecorder = LocalRecorder