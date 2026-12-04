import unittest
import numpy as np
import native_mixer

class NativeMixerTests(unittest.TestCase):
    def test_remote_audio_chunk_buffers_are_independent_under_load(self):
        from audio_buffer import AudioChunkBuffer
        names = ("remote:1", "remote:2", "remote:3")
        buffers = {name: AudioChunkBuffer() for name in names}
        expected = {name: [] for name in names}

        for index in range(5000):
            for source_index, name in enumerate(names):
                chunk = np.full((96 + source_index, 2), index + source_index / 10,
                                dtype=np.float32)
                buffers[name].append(chunk)
                expected[name].append(chunk)
                self.assertEqual(
                    buffers[name].frames,
                    sum(len(item) for item in expected[name]),
                )

        # Drain sources independently and verify order and frame accounting.
        for name in names:
            buffer = buffers[name]
            for chunk in expected[name]:
                actual = buffer.popleft()
                self.assertIs(actual, chunk)
            self.assertEqual(buffer.frames, 0)
            self.assertFalse(buffer)

        self.assertTrue(all(not buffers[name] for name in names))

    def test_native_loaded(self):
        self.assertIsNotNone(native_mixer._lib)

    def test_scalar_and_envelope(self):
        rng = np.random.default_rng(42)
        for frames in (1, 50, 256, 1024):
            src = rng.uniform(-1, 1, (frames, 2)).astype(np.float32)
            initial = rng.uniform(-1, 1, (frames, 2)).astype(np.float32)
            for gain in (0., 1., -0.5, 0.35, np.linspace(0, 1, frames, dtype=np.float32)[:, None]):
                dst = initial.copy()
                self.assertTrue(native_mixer.mix_add(dst, src, gain))
                np.testing.assert_allclose(dst, initial + src * gain, rtol=1e-6, atol=2e-7)

    def test_remote_resampling(self):
        rng = np.random.default_rng(42)
        for count in (1, 1012, 1024, 1036):
            src = rng.uniform(-1, 1, (count, 2)).astype(np.float32)
            for frames in (1, 1024):
                expected = np.column_stack([np.interp(np.linspace(0, count-1, frames), np.arange(count), src[:, ch]) for ch in range(2)]).astype(np.float32)
                actual = native_mixer.resample_stereo(src, frames)
                self.assertIsNotNone(actual)
                np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=2e-7)

    def test_streaming_packed_resampler(self):
        import ast
        from pathlib import Path
        import av
        tree = ast.parse((Path(__file__).resolve().parents[1] / "remote_controller.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "StreamingResampler")
        ns = {"np": np, "NativeRemoteResampler": native_mixer.NativeRemoteResampler}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<resampler>", "exec"), ns)
        rng = np.random.default_rng(42)
        for source, target in ((44100, 48000), (48000, 44100), (48000, 48000)):
            actual = ns["StreamingResampler"](source, target)
            reference = av.AudioResampler(format="fltp", layout="stereo", rate=target)
            for count in (317, 960, 882, 1024, 17, 960):
                block = rng.uniform(-0.5, 0.5, (count, 2)).astype(np.float32)
                out = actual.convert(block)
                frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(block.T), format="fltp", layout="stereo")
                frame.sample_rate = source
                frames = reference.resample(frame)
                expected = np.concatenate([f.to_ndarray().T for f in frames]) if frames else np.empty((0, 2), dtype=np.float32)
                self.assertEqual(out.shape, expected.shape)
                self.assertEqual(out.dtype, np.float32)
                self.assertTrue(out.flags.c_contiguous)
                np.testing.assert_allclose(out, expected, rtol=1e-5, atol=2e-6)

    def test_native_remote_resampler_and_opus_match_pyav(self):
        import av
        import ctypes
        import sys
        from pathlib import Path
        from remote_opus import RemoteOpusEncoder, RemoteOpusDecoder
        from unittest.mock import patch

        def dependency(name):
            if sys.platform == "win32":
                return native_mixer._pyav_library(av, name)
            root = Path(av.__file__).resolve().parent.parent / "av.libs"
            if not name.startswith("lib"):
                name = "lib" + name
            paths = sorted(root.glob(f"{name}-*.so*"))
            return ctypes.CDLL(str(paths[0])) if paths else None

        swr, avutil, opus = (dependency(name) for name in ("swresample", "avutil", "libopus"))
        if any(lib is None for lib in (swr, avutil, opus)):
            self.skipTest("PyAV's optional bundled library paths are unavailable")
        rng = np.random.default_rng(42)
        for source, target in ((44100, 48000), (48000, 44100), (48000, 11025)):
            native = native_mixer.NativeRemoteResampler(native_mixer._lib, swr, avutil, source, target)
            reference = av.AudioResampler(format="flt", layout="stereo", rate=target)
            for count in (1, 960, 317, 882, 17, 1024):
                block = rng.uniform(-.75, .75, (count, 2)).astype(np.float32)
                frame = av.AudioFrame.from_ndarray(block.reshape(1, -1), format="flt", layout="stereo")
                frame.sample_rate = source
                frames = reference.resample(frame)
                expected = (np.concatenate([item.to_ndarray().reshape(-1, 2) for item in frames])
                            if frames else np.empty((0, 2), dtype=np.float32))
                np.testing.assert_array_equal(native.convert(block), expected)
        for channels in (1, 2):
            for bitrate in (64000, 128000, 256000):
                native = native_mixer.NativeRemoteOpusEncoder(native_mixer._lib, opus, bitrate, channels)
                with patch.object(native_mixer.NativeRemoteOpusEncoder, "open", return_value=None):
                    reference = RemoteOpusEncoder(bitrate, channels)
                with patch.object(native_mixer.NativeRemoteOpusDecoder, "open", return_value=None):
                    receiver = RemoteOpusDecoder(2)
                native_receiver = native_mixer.NativeRemoteOpusDecoder(native_mixer._lib, opus, 2)
                for _ in range(5):
                    block = rng.uniform(-.75, .75, (960, channels)).astype(np.float32)
                    packets = native.encode(block)
                    self.assertEqual(packets, reference.encode(block))
                    expected = receiver.decode(packets[0])
                    actual = native_receiver.decode(packets[0])
                    self.assertEqual([frame.shape for frame in actual], [(960, 2)])
                    np.testing.assert_allclose(actual, expected, rtol=1e-5, atol=2e-6)
        with patch.object(native_mixer.sys, "platform", "win32"):
            self.assertIsNone(native_mixer.NativeRemoteOpusDecoder.open(av, 1))


    def test_remote_packet_hub_routes_rates_and_drops_oldest_per_subscriber(self):
        import threading
        from types import SimpleNamespace

        hub = native_mixer.NativeRemotePacketHub(native_mixer._lib)
        slow, fast, other = hub.subscribe(64000), hub.subscribe(64000), hub.subscribe(128000)
        slow_wire, fast_wire, other_wire = [], [], []
        sink = lambda wire: SimpleNamespace(sendall=lambda block: wire.append(bytes(block)))
        for index in range(12):
            hub.publish(64000, bytes([index, 0]))
            self.assertTrue(fast.send_next(sink(fast_wire), 0))
        hub.publish(128000, b"other")
        self.assertTrue(other.send_next(sink(other_wire), 0))
        for _ in range(9):
            self.assertTrue(slow.send_next(sink(slow_wire), 0))
        self.assertEqual(fast_wire, [bytes([0, 2, i, 0]) for i in range(12)])
        self.assertEqual(slow_wire, fast_wire[-8:])
        self.assertEqual(other_wire, [b"\x00\x05other"])

        waiting = threading.Event()
        result = []

        def consume():
            waiting.set()
            result.append(slow.send_next(sink(slow_wire), 4000))

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        self.assertTrue(waiting.wait(1))
        slow.close()
        worker.join(1)
        self.assertEqual(result, [False])
        hub.publish(64000, b"remaining")
        self.assertTrue(fast.send_next(sink(fast_wire), 0))
        self.assertEqual(fast_wire[-1], b"\x00\x09remaining")

    def test_native_remote_packet_reader_handles_fragmentation_and_limits(self):
        fn = native_mixer._lib.srb_remote_read_packet
        data = bytearray(b"\x00\x04abc\x00\x00\x01x\x0f\xa1")

        def receive(view):
            if not data:
                return 0
            view[0] = data.pop(0)
            return 1

        reader = native_mixer.NativeRemotePacketReader(fn, receive)
        self.assertEqual(reader.read(), b"abc\x00")
        self.assertEqual(reader.read(), b"x")
        with self.assertRaises(ValueError):
            reader.read()
        with self.assertRaises(EOFError):
            reader.read()
        data.extend(b"\x00\x02z")
        with self.assertRaises(EOFError):
            reader.read()
        def timeout(view):
            raise TimeoutError("TLS read timed out")
        with self.assertRaisesRegex(TimeoutError, "TLS read"):
            native_mixer.NativeRemotePacketReader(fn, timeout).read()

    def test_native_relay_analysis_pacing_and_receiver_drift(self):
        from unittest.mock import patch

        quiet = np.zeros((2205, 2), dtype=np.float32)
        loud = np.full((2205, 2), .25, dtype=np.float32)
        self.assertEqual(native_mixer.relay_silence(quiet, .01, 4410, False, 0), (False, 2205))
        self.assertEqual(native_mixer.relay_silence(quiet, .01, 4410, False, 2205), (True, 4410))
        self.assertEqual(native_mixer.relay_silence(loud, .01, 4410, True, 4410), (False, 0))
        for mode in (0, 1, 2):
            for tick in (1, 1.8, 2, 2.5):
                actual = native_mixer.relay_clock(tick, 2, 2205, mode)
                with patch.object(native_mixer, "_lib", None):
                    self.assertEqual(actual, native_mixer.relay_clock(tick, 2, 2205, mode))
        for available in (0, 1024, 5400, 10710, 12400, 64000):
            for primed in (False, True):
                args = available, 10710, 1024, primed
                actual = native_mixer.remote_jitter_plan(*args)
                with patch.object(native_mixer, "_lib", None):
                    self.assertEqual(actual, native_mixer.remote_jitter_plan(*args))

    def test_native_relay_pacer_unblocks_on_shutdown(self):
        import threading
        from unittest.mock import patch

        stop = threading.Event()
        with patch.object(native_mixer.sys, "platform", "win32"):
            pacer = native_mixer.RelayPacer(stop)
        self.assertTrue(pacer.handle)
        pacer.reset()
        entered = threading.Event()
        finished = threading.Event()

        def run():
            entered.set()
            pacer.wait(441000, 2)
            finished.set()

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1))
        stop.set()
        pacer.stop()
        self.assertTrue(finished.wait(1))
        worker.join(1)

    def test_native_duck_controller_preserves_hold_and_independent_envelopes(self):
        import math

        current = (1.0, 1.0, 0.0)
        manual, auto, deadline = current
        for now, enabled, voice, manual_active in (
                (1, True, True, False), (1.02, True, False, True),
                (1.2, True, False, False), (1.35, True, False, False),
                (1.4, False, False, True), (1.6, True, False, False)):
            manual_times, auto_times = (120, 300), (50, 180)
            got, new_manual, new_auto, new_deadline = native_mixer.duck_control(
                1024, 44100, current, now, enabled, voice, 300, .3, manual_active,
                manual_times, .4, auto_times,
            )
            if not enabled:
                deadline = 0
            elif voice:
                deadline = now + .3
            manual_active_target = .3 if manual_active else 1.0
            automatic_target = .4 if enabled and (voice or now < deadline) else 1.0
            start_manual, manual = native_mixer.duck_ramp(manual, manual_active_target,
                                                          *manual_times, 1024, 44100, .3)
            start_auto, auto = native_mixer.duck_ramp(auto, automatic_target,
                                                      *auto_times, 1024, 44100, .4)
            expected = np.minimum(np.linspace(start_manual, manual, 1024, dtype=np.float32),
                                  np.linspace(start_auto, auto, 1024, dtype=np.float32))[:, None]
            np.testing.assert_allclose(got, expected, atol=1e-7)
            self.assertTrue(math.isclose(new_manual, manual) and math.isclose(new_auto, auto))
            self.assertAlmostEqual(new_deadline, deadline)
            current = new_manual, new_auto, new_deadline

    def test_native_encoder_meter_and_vst_peak_protection(self):
        from unittest.mock import patch

        level = (.1, .1, .4, 2)
        for block in (np.array([-.8, 1.2, .4], dtype=np.float32),
                      np.array([-.1, .2], dtype=np.float32)):
            for mode in (False, True):
                data = block.astype("<f4").tobytes() if mode else block
                actual = native_mixer.encoder_meter(level, data, decoded=mode)
                with patch.object(native_mixer, "_lib", None):
                    self.assertEqual(actual, native_mixer.encoder_meter(level, data, decoded=mode))
        self.assertIsNone(native_mixer.encoder_meter(level, np.array([np.nan], dtype="<f4").tobytes(),
                                                     decoded=True))
        audio = np.array([[.9, -.2], [-.8, .4]], dtype=np.float32)
        for protect in (False, True):
            actual, observed = native_mixer.vst_output(audio, 1.5, protect, .89)
            with patch.object(native_mixer, "_lib", None):
                expected, peak = native_mixer.vst_output(audio, 1.5, protect, .89)
            self.assertEqual(observed, peak)
            np.testing.assert_allclose(actual, expected, atol=1e-7)
        np.testing.assert_array_equal(audio, np.array([[.9, -.2], [-.8, .4]], dtype=np.float32))

    def test_native_vst_exchange_preserves_wire_format_and_rejects_bad_audio(self):
        import ctypes
        import struct

        io_type = ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t)
        exchange = native_mixer._lib.srb_vst_exchange
        exchange.argtypes = [ctypes.c_void_p, io_type, ctypes.c_void_p, io_type,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        exchange.restype = ctypes.c_int
        block = np.arange(14, dtype="<f4").reshape(7, 2)
        header = struct.pack("<4sII", b"VST1", len(block), 2)
        for response, result in ((header + block.tobytes(), 1), (header[:4], 0),
                                 (b"BAD!" + header[4:], -1),
                                 (header + np.full_like(block, np.nan).tobytes(), -2)):
            pending, sent = bytearray(response), bytearray()

            @io_type
            def read(_, target, size):
                data = bytes(pending[:min(3, size)])
                del pending[:len(data)]
                ctypes.memmove(target, data, len(data))
                return len(data)

            @io_type
            def write(_, data, size):
                size = min(5, size)
                sent.extend(ctypes.string_at(data, size))
                return size

            output = np.empty_like(block)
            self.assertEqual(exchange(None, read, None, write, block.ctypes.data,
                                      output.ctypes.data, len(block)), result)
            self.assertEqual(sent, header + block.tobytes())
            if result == 1:
                np.testing.assert_array_equal(output, block)

    def test_native_scheduled_dtmf_preserves_default_tones_and_gaps(self):
        for rate in (8000, 44100, 48000):
            tones = [(697, 1209), (941, 1633), (770, 1477)]
            segments = []
            for first, second in tones:
                if segments:
                    segments.append(np.zeros(int(rate * .1), dtype=np.float32))
                segments.append(native_mixer.generate_dtmf_native(int(rate * .25), .25,
                                                                  first, second, int(rate * .01)))
            expected = native_mixer.pcm16le(np.concatenate(segments))
            self.assertEqual(native_mixer.scheduled_dtmf_pcm(tones, rate), expected)

    def test_native_distribution_frames_keep_protocol_and_validate_limits(self):
        import struct
        from remote_bridge_http_frames import TunnelFrames
        from unittest.mock import patch

        class Connection:
            def __init__(self):
                self.data = bytearray()
            def sendall(self, value):
                self.data.extend(value)
            def recv_into(self, view):
                count = min(len(self.data), len(view), 3)
                view[:count] = self.data[:count]
                del self.data[:count]
                return count

        wire = Connection()
        with patch.object(native_mixer.sys, "platform", "win32"):
            frames = TunnelFrames(wire)
            self.assertIsNotNone(frames._native)
        frames.send_control({"title": "emisión"})
        frames.send_audio("/radio", b"pcm\x00")
        self.assertEqual(frames.receive(), (1, {"title": "emisión"}))
        self.assertEqual(frames.receive(), (2, ("/radio", b"pcm\x00")))
        wire.data.extend(struct.pack("!BIH", 2, 4, 3) + b"ab")
        with self.assertRaisesRegex(ValueError, "mount length"):
            frames.receive()
        wire.data.extend(struct.pack("!BI", 1, 65537))
        with self.assertRaisesRegex(ValueError, "frame size"):
            frames.receive()

    def test_native_audience_hub_preserves_burst_and_both_overflow_policies(self):
        import queue

        hub = native_mixer.NativeAudienceHub(native_mixer._lib, 2)
        for packet in (b"old", b"first", b"second"):
            hub.publish(packet)
        live = hub.subscribe(2)
        lagging = hub.subscribe(2, disconnect_on_overflow=True)
        other = native_mixer.NativeAudienceHub(native_mixer._lib, 0).subscribe(2)
        self.assertEqual(live.get(timeout=0), b"first")
        hub.publish(b"third")
        self.assertTrue(lagging.is_closed())
        with self.assertRaises(queue.Empty):
            lagging.get(timeout=0)
        hub.publish(b"last")
        self.assertEqual(live.get(timeout=0), b"third")
        self.assertEqual(live.get(timeout=0), b"last")
        with self.assertRaises(queue.Empty):
            other.get(timeout=0)
        warm = hub.subscribe(1)
        self.assertEqual(warm.get(timeout=0), b"third")

    def test_native_icy_stream_respects_audio_boundaries_and_title_changes(self):
        writer = native_mixer.NativeIcyStream(native_mixer._lib, 4)
        titles = ["Día's\x00", "Día's\x00", "é" * 2500]
        changes = iter(titles)
        sent = []

        def send(block):
            sent.append(bytes(block))

        writer.send(b"ab", send, lambda: self.fail("no boundary"))
        writer.send(b"cdefghijklxy", send, lambda: next(changes))

        def metadata(title):
            label = ("StreamTitle='" + title.replace("'", "’").replace("\x00", "") + "';").encode("utf-8")[:4080]
            count = (len(label) + 15) // 16
            return bytes([count]) + label.ljust(count * 16, b"\x00")

        self.assertEqual(b"".join(sent),
                         b"abcd" + metadata(titles[0]) + b"efgh\x00ijkl" + metadata(titles[2]) + b"xy")

    def test_native_audience_source_retries_idle_socket_and_stops_before_stale_publish(self):
        from unittest.mock import patch

        packets = iter([TimeoutError(), b"first", b"second", b"stale"])
        current = True
        sent = []

        class Socket:
            def recv_into(self, dst):
                nonlocal current
                packet = next(packets)
                if isinstance(packet, Exception):
                    raise packet
                dst[:len(packet)] = packet
                if packet == b"stale":
                    current = False
                return len(packet)

        def publish(data):
            sent.append(data)
            return True

        with patch.object(native_mixer.sys, "platform", "win32"):
            self.assertTrue(native_mixer.pump_audience_source(Socket(), lambda: current, publish))
        self.assertEqual(sent, [b"first", b"second"])

    def test_native_bus_dispatch_preserves_markers_ownership_and_destination_isolation(self):
        import queue

        first = native_mixer.NativeBusQueue(native_mixer._lib, 4, 3)
        second = native_mixer.NativeBusQueue(native_mixer._lib, 4, 3)
        def block(value):
            return np.full((4, 2), value, dtype=np.float32)

        self.assertEqual(first.push_latest(block(1)), 0)
        self.assertEqual(first.push_latest(None), 0)
        self.assertEqual(first.push_latest(block(2)), 0)
        self.assertEqual(first.push_latest(block(3)), 1)
        self.assertEqual(second.push_latest(block(9)), 0)
        self.assertIsNone(first.get_nowait())
        previous = first.get_nowait()
        np.testing.assert_array_equal(previous, block(2))
        np.testing.assert_array_equal(first.get_nowait(), block(3))
        np.testing.assert_array_equal(second.get_nowait(), block(9))
        np.testing.assert_array_equal(previous, block(2))
        with self.assertRaises(queue.Empty):
            first.get_nowait()
        first.close()
        self.assertEqual(first.push_latest(block(4)), 0)
        with self.assertRaises(queue.Empty):
            first.get(timeout=1)

    def test_native_broadcast_clock_cancel_interrupts_next_block(self):
        import threading
        from unittest.mock import patch

        stop = threading.Event()
        with patch.object(native_mixer.sys, "platform", "win32"):
            clock = native_mixer.BroadcastClock(10.0, stop)
        self.assertTrue(clock.handle)
        self.assertTrue(clock.next())
        entered = threading.Event()
        advances = []

        def wait():
            entered.set()
            advances.append(clock.next())

        worker = threading.Thread(target=wait, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1))
        clock.stop()
        worker.join(1)
        self.assertEqual(advances, [False])
        self.assertFalse(clock.next())

    def test_native_queue(self):
        q = native_mixer.NativeAudioQueue()
        a = np.arange(12, dtype=np.float32).reshape(6, 2)
        b = a + 100
        q.append(a)
        q.append(b)
        self.assertEqual(q.frames, 12)
        np.testing.assert_array_equal(q.read(2), a[:2])
        self.assertEqual(q.frames, 10)
        q.drop()
        self.assertEqual(q.frames, 6)
        self.assertEqual(len(q), 1)
        np.testing.assert_array_equal(q.read(8), np.vstack((b, np.zeros((2, 2), dtype=np.float32))))
        self.assertEqual(q.frames, 0)
        self.assertEqual(len(q), 0)

    def test_envelopes(self):
        for frames in (1, 1024):
            for entering in (True, False):
                for elapsed in (-0.01, 0.01, 0.2):
                    p = np.clip((elapsed + np.arange(frames)/44100)/0.03, 0, 1)
                    expected = (p if entering else 1-p).astype(np.float32)[:, None]
                    np.testing.assert_allclose(native_mixer.transition_envelope(frames, elapsed, 0.03, 44100, entering), expected, atol=1e-7)
            expected = np.minimum(np.linspace(1, .2, frames, dtype=np.float32), np.linspace(.3, 1, frames, dtype=np.float32))[:, None]
            np.testing.assert_allclose(native_mixer.duck_envelope(frames, 1, .2, .3, 1), expected, atol=1e-7)

    def test_voice_rms(self):
        self.assertTrue(hasattr(native_mixer._lib, "srb_voice_rms"))
        rng = np.random.default_rng(42)
        for block in (np.zeros((1024, 2), dtype=np.float32),
                      np.tile(np.array([[0.01, 0.8]], dtype=np.float32), (1024, 1)),
                      rng.uniform(-1, 1, (1024, 2)).astype(np.float32)):
            reference = block.astype(np.float64)
            expected = float(np.sqrt(np.max(np.mean(reference * reference, axis=0))))
            self.assertAlmostEqual(native_mixer.voice_rms(block), expected, delta=1e-7)
            fallback = float(np.sqrt(np.max(np.mean(block * block, axis=0))))
            self.assertAlmostEqual(native_mixer.voice_rms(block[::-1]), fallback, delta=1e-5)
            self.assertAlmostEqual(native_mixer.voice_rms(block[::-1]), expected, delta=1e-5)

    def test_tone_power(self):
        for freqs, frames in (([697,770,852,941,1209,1336,1477,1633],1764), ([30,40,50],44100), ([700,900],5292)):
            t = np.arange(frames)/44100
            bank = np.exp(-2j*np.pi*np.array(freqs)[:,None]*t)
            native = native_mixer.TonePowerBank(bank)
            self.assertIsNotNone(native.fn)
            samples = (np.sin(2*np.pi*freqs[0]*t)+np.sin(2*np.pi*freqs[-1]*t))*np.hanning(frames)
            np.testing.assert_allclose(native.power(samples), abs(bank @ samples)**2, rtol=1e-7, atol=1e-7)

    def test_pcm16le(self):
        data = np.array([[-2, 2], [-1, 1], [-.5, .5], [np.nan, np.inf], [-np.inf, 0]], dtype=np.float32)
        expected = (np.nan_to_num(np.clip(data, -1, 1), nan=0.0)*np.float32(32767)).astype("<i2").tobytes()
        self.assertEqual(native_mixer.pcm16le(data), expected)
        self.assertEqual(native_mixer.pcm16le(data[::-1]), np.frombuffer(expected, dtype="<i2").reshape(-1, 2)[::-1].tobytes())

    def test_peak_level(self):
        self.assertTrue(hasattr(native_mixer._lib, "srb_peak"))
        for values in ([0, 0], [-1.25, .5], [0, np.inf]):
            block = np.array(values, dtype=np.float32)
            self.assertEqual(native_mixer.peak_level(block), float(np.max(np.abs(block))))
        self.assertTrue(np.isnan(native_mixer.peak_level(np.array([0, np.nan], dtype=np.float32))))

    def test_modulated_delay(self):
        rng = np.random.default_rng(42)
        for size, rate, depth, delay, mix in ((2870,.8,3,15,.3),(1106,.3,2,3,.35)):
            joined = rng.uniform(-1,1,(size+1024,2)).astype(np.float32)
            phase = .7 + np.arange(1024)*(2*np.pi*rate/44100)
            wet = np.empty((1024,2),dtype=np.float32)
            for ch in range(2):
                read = size+np.arange(1024)-np.clip((delay+depth*np.sin(phase+ch*np.pi))*44100/1000,1,size-2)
                low = np.floor(read).astype(int)
                frac = read-low
                wet[:,ch] = joined[low,ch]*(1-frac)+joined[low+1,ch]*frac
            expected = joined[size:]*(1-mix)+wet*mix
            np.testing.assert_allclose(native_mixer.modulated_delay(joined,size,44100,.7,rate,depth,delay,100,mix),expected,atol=2e-7)

    def test_remote_pcm_decode_all_values(self):
        raw = np.arange(-32768, 32768, dtype=np.int32).astype("<i2").tobytes()
        expected = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        self.assertTrue(hasattr(native_mixer._lib, "srb_decode_pcm16le"))
        np.testing.assert_array_equal(native_mixer.decode_pcm16le(raw), expected)
        with self.assertRaises(ValueError):
            native_mixer.decode_pcm16le(b"\x00")

    def test_remote_pcm_stereo_layout(self):
        self.assertTrue(hasattr(native_mixer._lib, "srb_decode_remote_pcm16le"))
        raw = np.arange(-32768, 32768, dtype=np.int32).astype("<i2").tobytes()
        for channels in (1, 2):
            for packet in (raw, b""):
                expected = np.frombuffer(packet, dtype="<i2").astype(np.float32).reshape(-1, channels) / 32768
                if channels == 1:
                    expected = np.repeat(expected, 2, axis=1)
                np.testing.assert_array_equal(native_mixer.decode_remote_pcm16le(packet, channels), expected)
            with self.assertRaises(ValueError):
                native_mixer.decode_remote_pcm16le(b"\x00", channels)
        with self.assertRaises(ValueError):
            native_mixer.decode_remote_pcm16le(b"\x00\x00", 2)

    def test_remote_pcm_encode(self):
        self.assertTrue(hasattr(native_mixer._lib, "srb_encode_remote_pcm16le"))
        rng = np.random.default_rng(42)
        special = np.array([[np.nan, 0], [np.inf, -np.inf], [2, -2],
                            [1, 1], [-1, -1], [0, 0]], dtype=np.float32)
        ties = ((np.arange(-32767, 32767, dtype=np.float32) + .5) / 32767)
        blocks = [special, np.column_stack((ties, ties)),
                  rng.uniform(-2, 2, (960, 2)).astype(np.float32),
                  np.empty((0, 2), dtype=np.float32)]
        for block in blocks:
            for channels in (1, 2):
                with np.errstate(invalid="ignore"):
                    pcm = block.mean(axis=1, keepdims=True) if channels == 1 else block
                    expected = np.rint(np.clip(np.nan_to_num(pcm), -1, 1)*32767).astype("<i2").tobytes()
                    self.assertEqual(native_mixer.encode_remote_pcm16le(block, channels), expected)

    def test_remote_frame_buffer_continuity(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse((Path(__file__).resolve().parents[1] / "remote_controller.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "RemoteFrameBuffer")
        ns = {"np": np, "NativeAudioQueue": native_mixer.NativeAudioQueue, "deque": __import__("collections").deque}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<remote buffer>", "exec"), ns)
        rng = np.random.default_rng(42)
        source = rng.uniform(-1, 1, (10000, 2)).astype(np.float32)
        for native in (True, False):
            with patch.dict(ns, {"NativeAudioQueue": native_mixer.NativeAudioQueue if native else lambda: None}):
                fifo = ns["RemoteFrameBuffer"]()
            self.assertEqual(fifo.native is not None, native)
            offset = 0
            output = []
            for start in range(0, len(source), 317):
                fifo.append(source[start:start+317])
                fifo.append(source[:0])
                while fifo.frames >= 960:
                    output.append(fifo.read(960))
                    offset += 960
                self.assertEqual(fifo.frames, min(start+317, len(source))-offset)
            output.append(fifo.read(fifo.frames))
            np.testing.assert_array_equal(np.concatenate(output), source)
            self.assertEqual(fifo.frames, 0)
            with self.assertRaises(ValueError):
                fifo.read(1)

    def test_gain_clip_inplace(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_gain_clip_float"))
        rng = np.random.default_rng(42)
        source = rng.uniform(-3, 3, (1024, 2)).astype(np.float32)
        source[:3] = [[np.nan, np.inf], [-np.inf, -0.0], [1.0, -1.0]]
        for gain in (0.0, 0.01, 0.5, 1.0, 1.5, 2.0):
            with np.errstate(invalid="ignore"):
                expected = np.clip(source * np.float32(gain), -1, 1)
                for native in (True, False):
                    block = source.copy()
                    with patch.object(native_mixer, "_lib", native_mixer._lib if native else None):
                        self.assertIs(native_mixer.gain_clip_inplace(block, gain), block)
                    np.testing.assert_array_equal(block, expected)
                block = source.copy()[::2]
                native_mixer.gain_clip_inplace(block, gain)
                np.testing.assert_array_equal(block, expected[::2])

    def test_remote_fade_continuity(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_remote_fade"))
        rng = np.random.default_rng(42)
        for channels in (1, 2):
            for start, step in ((0., 1/2400), (1., -1/2400), (0.4, 1/48000)):
                actual_state = reference_state = start
                for count in (317, 0, 960, 1024, 882):
                    block = rng.uniform(-1, 1, (count, channels)).astype(np.float32)
                    actual, actual_state = native_mixer.remote_fade(block, actual_state, step)
                    with patch.object(native_mixer, "_lib", None):
                        expected, reference_state = native_mixer.remote_fade(block, reference_state, step)
                    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-7)
                    self.assertAlmostEqual(actual_state, reference_state, places=7)

    def test_track_resampling_and_windows(self):
        rng = np.random.default_rng(42)
        self.assertTrue(hasattr(native_mixer._lib, "srb_resample_track_window"))
        for frames in (1, 317, 4097):
            audio = rng.uniform(-1, 1, (frames, 2)).astype(np.float32)
            for ratio in (44100/48000, 48000/44100, 2.0):
                count = max(1, round(frames * ratio))
                scale = (frames-1)/max(1, count-1)
                p = np.arange(count, dtype=np.float64)*scale
                left = np.minimum(p.astype(np.int64), frames-1)
                right = np.minimum(left+1, frames-1)
                expected = audio[left]+(audio[right]-audio[left])*(p-left).astype(np.float32)[:, None]
                out = np.empty_like(expected)
                self.assertTrue(native_mixer.resample_track_into(out, audio, scale))
                np.testing.assert_allclose(out, expected, rtol=1e-6, atol=2e-7)
                chunks = []
                for pos in range(0, count, 317):
                    end = min(count, pos+317)
                    lo, hi = int(left[pos]), int(right[end-1])+1
                    chunk = native_mixer.resample_track_window(audio[lo:hi], pos, end-pos, scale, lo, frames)
                    self.assertIsNotNone(chunk)
                    chunks.append(chunk)
                np.testing.assert_allclose(np.concatenate(chunks), expected, rtol=1e-6, atol=2e-7)

    def test_native_silence_analysis(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_max_channel_power"))
        self.assertTrue(hasattr(native_mixer._lib, "srb_audible_window"))
        rng = np.random.default_rng(42)
        for channels in (1, 2):
            audio = rng.uniform(-1, 1, (1027, channels)).astype(np.float32)
            expected = float(np.max(np.mean(audio.astype(np.float64)**2, axis=0)))
            self.assertAlmostEqual(native_mixer.max_channel_power(audio), expected, places=12)
            audio[:320] = 0
            audio[640:] = 0
            for block in (audio, audio*0, audio[:1], audio[::2]):
                for reverse in (False, True):
                    actual = native_mixer.audible_window(block, 160, 0.1, reverse)
                    with patch.object(native_mixer, "_lib", None):
                        expected = native_mixer.audible_window(block, 160, 0.1, reverse)
                    self.assertEqual(actual, expected)

    def test_input_gain_and_gate(self):
        audio = np.linspace(-2, 2, 514, dtype=np.float32).reshape(-1, 2)
        for gain in (0., .3, 2., 15.):
            np.testing.assert_allclose(native_mixer.scale_audio(audio, gain), audio*gain)
        for n in (1, 2, 257):
            expected = audio[:n]*np.linspace(.1, .9, n, dtype=np.float32)[:, None]
            np.testing.assert_allclose(native_mixer.gate_envelope(audio[:n], .1, .9), expected, atol=1e-7)

    def test_delay_and_reverb_state(self):
        rng = np.random.default_rng(42)
        audio = rng.uniform(-.5, .5, (513, 2)).astype(np.float32)
        left = np.zeros(37, np.float32)
        right = left.copy()
        ref_l, ref_r = left.copy(), right.copy()
        pos = 0
        for start in range(0, len(audio), 23):
            block = audio[start:start+23]
            out = np.empty_like(block)
            self.assertTrue(native_mixer.stereo_delay_into(out, block, left, right, pos, 7, 13, .35, .3))
            expected = np.empty_like(block)
            for i, (a,b) in enumerate(block):
                p = (pos+i)%37
                l,r = ref_l[(p-7)%37],ref_r[(p-13)%37]
                ref_l[p],ref_r[p] = a+l*np.float32(.35),b+r*np.float32(.35)
                expected[i] = a*np.float32(.7)+l*np.float32(.3),b*np.float32(.7)+r*np.float32(.3)
            np.testing.assert_allclose(out, expected, atol=2e-7)
            pos = (pos+len(block))%37
        np.testing.assert_allclose(left, ref_l, atol=2e-7)
        np.testing.assert_allclose(right, ref_r, atol=2e-7)
        for comb in (False, True):
            buf = np.zeros(17, np.float32)
            ref = buf.copy()
            pos, state, ref_state = 0, 0., 0.
            for start in range(0, len(audio), 23):
                x = audio[start:start+23,0].copy()
                out, expected = np.empty_like(x), np.empty_like(x)
                if comb:
                    state = native_mixer.reverb_comb_into(out,x,buf,pos,.8,.25,state)
                    self.assertIsNotNone(state)
                else:
                    self.assertTrue(native_mixer.reverb_allpass_into(out,x,buf,pos,.55))
                for i,v in enumerate(x):
                    p = (pos+i)%17
                    old = ref[p]
                    if comb:
                        ref_state = .75*float(old)+.25*ref_state
                        expected[i] = old
                        ref[p] = v+np.float32(ref_state)*np.float32(.8)
                    else:
                        ref[p] = v+old*np.float32(.55)
                        expected[i] = old-ref[p]*np.float32(.55)
                np.testing.assert_allclose(out, expected, atol=3e-7)
                np.testing.assert_allclose(buf, ref, atol=3e-7)
                pos = (pos+len(x))%17

    def test_reverb_predelay_and_mix(self):
        rng = np.random.default_rng(7)
        audio = rng.uniform(-1,1,(31,2)).astype(np.float32)
        for delay in (0, 1, 20, 32):
            buf = np.zeros(64,np.float32)
            ref = buf.copy()
            pos = 53
            out = native_mixer.reverb_predelay(audio,buf,pos,delay)
            self.assertIsNotNone(out)
            expected = []
            for i,row in enumerate(audio):
                p = (pos+i)%64
                ref[p] = (row[0]+row[1])*np.float32(.5)
                expected.append(ref[(p-delay)%64])
            np.testing.assert_allclose(out,expected,atol=1e-7)
            np.testing.assert_array_equal(buf,ref)
        l,r = audio[:,0].copy(),audio[:,1].copy()
        out = native_mixer.reverb_mix(audio,l,r,.8,.2,.7,.5)
        self.assertIsNotNone(out)
        expected = audio*np.float32(.7)+np.column_stack((l*np.float32(.8)+r*np.float32(.2),r*np.float32(.8)+l*np.float32(.2)))*np.float32(.5)
        np.testing.assert_allclose(out,expected,atol=2e-7)

    def test_automatic_ducking_detects_active_microphone_and_line_without_gating_inputs(self):
        import ast, time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_ducking_envelope")
        ns = {"np": np, "time": time, "voice_rms": lambda block: 1.0,
              "duck_envelope": lambda *args: None, "duck_control": lambda *args: None,
              "remote_fade": native_mixer.remote_fade}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_ducking_envelope": ns["_ducking_envelope"]})

        for source_id, active_name in (("mic_1", "mic1_active"), ("line_1", "line1_active")):
            cfg = SimpleNamespace(
                ducking_voice_enabled=True, ducking_voice_threshold_db=-30.0,
                ducking_voice_sources=[source_id], ducking_voice_hold_ms=250,
                ducking_attenuation_pct=50.0, ducking_voice_pct=30.0,
                ducking_manual_down_ms=100, ducking_manual_up_ms=200,
                ducking_voice_down_ms=120, ducking_voice_up_ms=240,
                mic1_active=False, line1_active=False,
            )
            setattr(cfg, active_name, True)
            bus = Bus()
            bus.block_size, bus.sample_rate = 480, 48000
            bus.manual_ducking = False
            bus.manual_duck_gain = 1.0
            bus.auto_duck_gain = 1.0
            ramp_targets = []

            def ramp(current, target, down, up, frames, rate, floor):
                ramp_targets.append(target)
                return current, target

            bus._duck_ramp = ramp
            input_block = np.full((480, 2), 0.25, dtype=np.float32)
            dry = {source_id: input_block}
            ns["audio_config"] = cfg
            ns["time"] = SimpleNamespace(monotonic=lambda: 10.0)
            envelope = bus._ducking_envelope(dry)

            self.assertEqual(ramp_targets, [1.0, 0.3])
            self.assertAlmostEqual(float(envelope[-1, 0]), 0.3, places=6)
            self.assertTrue(np.all(input_block == 0.25))
            self.assertIn(source_id, dry)
    def test_manual_and_automatic_ducking_keep_independent_targets_and_recover(self):
        import ast
        from pathlib import Path
        from types import SimpleNamespace
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_ducking_envelope")
        clock = SimpleNamespace(now=10.0)
        ns = {
            "np": np,
            "time": SimpleNamespace(monotonic=lambda: clock.now),
            "voice_rms": lambda block: float(np.max(np.abs(block))),
            "duck_envelope": lambda *args: None, "duck_control": lambda *args: None,
              "remote_fade": native_mixer.remote_fade,
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_ducking_envelope": ns["_ducking_envelope"]})
        cfg = SimpleNamespace(
            ducking_voice_enabled=True, ducking_voice_threshold_db=-30.0,
            ducking_voice_sources=["mic_1"], ducking_voice_hold_ms=100,
            ducking_attenuation_pct=50.0, ducking_voice_pct=30.0,
            ducking_manual_down_ms=100, ducking_manual_up_ms=200,
            ducking_voice_down_ms=120, ducking_voice_up_ms=240,
            mic1_active=True,
        )
        ns["audio_config"] = cfg
        bus = Bus()
        bus.block_size, bus.sample_rate = 480, 48000
        bus.manual_ducking = True
        bus.manual_duck_gain = 1.0
        bus.auto_duck_gain = 1.0
        ramp_calls = []

        def ramp(current, target, down, up, frames, rate, floor):
            ramp_calls.append((target, down, up))
            return current, target

        bus._duck_ramp = ramp
        original = np.full((480, 2), 0.8, dtype=np.float32)
        envelope = bus._ducking_envelope({"mic_1": original})
        self.assertEqual(ramp_calls, [(0.5, 100, 200), (0.3, 120, 240)])
        self.assertAlmostEqual(float(envelope[-1, 0]), 0.3, places=6)
        self.assertEqual(bus.manual_duck_gain, 0.5)
        self.assertEqual(bus.auto_duck_gain, 0.3)
        np.testing.assert_allclose(original, 0.8, atol=1e-7)

        # Once the voice hold expires, automatic ducking recovers while
        # manual attenuation remains active and unchanged.
        clock.now = 10.2
        ramp_calls.clear()
        envelope = bus._ducking_envelope({"mic_1": np.zeros((480, 2), dtype=np.float32)})
        self.assertEqual(ramp_calls, [(0.5, 100, 200), (1.0, 120, 240)])
        self.assertAlmostEqual(float(envelope[-1, 0]), 0.5, places=6)
        self.assertEqual(bus.manual_duck_gain, 0.5)
        self.assertEqual(bus.auto_duck_gain, 1.0)

    def test_ducking_scans_all_selected_inputs_and_ignores_inactive_sources(self):
        import ast, time
        from pathlib import Path
        from types import SimpleNamespace
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_ducking_envelope")
        ns = {
            "np": np,
            "time": SimpleNamespace(monotonic=lambda: 50.0),
            "voice_rms": lambda block: float(np.sqrt(np.mean(np.square(block)))),
            "duck_envelope": lambda *args: None, "duck_control": lambda *args: None,
              "remote_fade": native_mixer.remote_fade,
        }
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_ducking_envelope": ns["_ducking_envelope"]})
        cfg = SimpleNamespace(
            ducking_voice_enabled=True, ducking_voice_threshold_db=-30.0,
            ducking_voice_sources=["mic_1", "line_1", "mic_2"],
            ducking_voice_hold_ms=250, ducking_attenuation_pct=50.0,
            ducking_voice_pct=25.0, ducking_manual_down_ms=100,
            ducking_manual_up_ms=200, ducking_voice_down_ms=150,
            ducking_voice_up_ms=300, mic1_active=False,
            line1_active=True, mic2_active=True,
        )
        ns["audio_config"] = cfg
        bus = Bus()
        bus.block_size, bus.sample_rate = 480, 48000
        bus.manual_ducking = False
        bus.manual_duck_gain = 1.0
        bus.auto_duck_gain = 1.0
        targets = []

        def ramp(current, target, down, up, frames, rate, floor):
            targets.append(target)
            return current, target

        bus._duck_ramp = ramp
        inactive_loud_mic = np.full((480, 2), 0.9, dtype=np.float32)
        active_line = np.full((480, 2), 0.1, dtype=np.float32)
        active_quiet_mic = np.zeros((480, 2), dtype=np.float32)
        envelope = bus._ducking_envelope({
            "mic_1": inactive_loud_mic,
            "line_1": active_line,
            "mic_2": active_quiet_mic,
        })
        self.assertEqual(targets, [1.0, 0.25])
        self.assertAlmostEqual(float(envelope[-1, 0]), 0.25, places=6)
        np.testing.assert_allclose(inactive_loud_mic, 0.9, atol=1e-7)
        np.testing.assert_allclose(active_line, 0.1, atol=1e-7)
        np.testing.assert_allclose(active_quiet_mic, 0.0, atol=1e-7)

    def test_native_duck_ramp_and_gate_rms(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_duck_ramp"))
        self.assertTrue(hasattr(native_mixer._lib, "srb_gate_rms"))
        for current, target in ((1., .2), (.2, 1.), (.4, .4), (.21, .2)):
            for down, up in ((0, 0), (100, 500), (500, 100)):
                args = (current, target, down, up, 480, 48000, .2)
                actual = native_mixer.duck_ramp(*args)
                with patch.object(native_mixer, "_lib", None):
                    expected = native_mixer.duck_ramp(*args)
                np.testing.assert_allclose(actual, expected, atol=1e-12)
        rng = np.random.default_rng(42)
        for block in (np.zeros((480,2),np.float32), rng.uniform(-1,1,(480,2)).astype(np.float32)):
            actual = native_mixer.gate_rms(block)
            with patch.object(native_mixer, "_lib", None):
                expected = native_mixer.gate_rms(block)
            self.assertAlmostEqual(actual, expected, places=6)

    def test_native_queue_read_into_reuses_caller_buffer(self):
        q = native_mixer.NativeAudioQueue()
        source = np.arange(20, dtype=np.float32).reshape(10, 2)
        q.append(source[:6])
        q.append(source[6:])
        target = np.full((8, 2), -99, dtype=np.float32)
        returned = q.read_into(target)
        self.assertEqual(returned, 8)
        np.testing.assert_array_equal(target, source[:8])
        self.assertEqual(q.frames, 2)
        # A short read zero-fills only the unused tail of the caller buffer.
        tail = np.full((5, 2), -99, dtype=np.float32)
        returned = q.read_into(tail)
        self.assertEqual(returned, 2)
        np.testing.assert_array_equal(tail[:2], source[8:])
        np.testing.assert_array_equal(tail[2:], 0)
        self.assertEqual(q.frames, 0)
        with self.assertRaises(ValueError):
            q.read_into(np.empty((4, 2), dtype=np.float64))
        with self.assertRaises(ValueError):
            q.read_into(np.empty((4, 2), dtype=np.float32)[:, ::-1])

    def test_native_queue_reusable_read_buffer_is_queue_local(self):
        first = native_mixer.NativeAudioQueue()
        second = native_mixer.NativeAudioQueue()
        a = np.full((16, 2), 0.25, dtype=np.float32)
        b = np.full((16, 2), 0.75, dtype=np.float32)
        first.append(a)
        second.append(b)

        first_view = first.read_reusable(16)
        first_snapshot = first_view.copy()
        np.testing.assert_array_equal(first_snapshot, a)

        second_view = second.read_reusable(16)
        second_snapshot = second_view.copy()
        self.assertIsNot(first_view, second_view)
        np.testing.assert_array_equal(second_snapshot, b)

        first.append(a)
        reused = first.read_reusable(16)
        self.assertIs(first_view, reused)
        np.testing.assert_array_equal(reused, a)

        first.append(a)
        resized = first.read_reusable(8)
        self.assertEqual(resized.shape, (8, 2))
        np.testing.assert_array_equal(resized, a[:8])
        self.assertTrue(np.shares_memory(first_view, resized))
        first.append(a)
        grown = first.read_reusable(16)
        self.assertIs(grown, first_view)
        np.testing.assert_array_equal(grown, a)
        np.testing.assert_array_equal(second_view, b)

    def test_native_queue_trim_partial_head_and_last_block(self):
        q = native_mixer.NativeAudioQueue()
        first = np.arange(20, dtype=np.float32).reshape(10, 2)
        second = np.full((8, 2), 42, dtype=np.float32)
        third = np.full((12, 2), 99, dtype=np.float32)
        q.trim(0)
        q.append(first)
        q.append(second)
        q.append(third)
        np.testing.assert_array_equal(q.read(3), first[:3])
        q.trim(20)
        self.assertEqual(q.frames, 20)
        self.assertEqual(len(q), 2)
        q.trim(0)
        self.assertEqual(q.frames, 12)
        self.assertEqual(len(q), 1)
        np.testing.assert_array_equal(q.read(12), third)
        self.assertEqual(q.frames, 0)

    def test_native_queue_variable_blocks_and_overflow(self):
        from collections import deque
        rng = np.random.default_rng(2026)
        queue = native_mixer.NativeAudioQueue()
        reference = deque()
        for i in range(500):
            block = rng.standard_normal((int(rng.integers(1, 1024)), 2)).astype(np.float32)
            queue.append(block)
            reference.append(block.copy())
            queue.trim(4096)
            while sum(map(len, reference)) > 4096 and len(reference) > 1:
                reference.popleft()
            if i % 3 != 0:
                count = int(rng.integers(1, 1500))
                expected = np.zeros((count, 2), np.float32)
                pos = 0
                while reference and pos < count:
                    head = reference.popleft()
                    take = min(len(head), count-pos)
                    expected[pos:pos+take] = head[:take]
                    pos += take
                    if take < len(head):
                        reference.appendleft(head[take:])
                np.testing.assert_array_equal(queue.read(count), expected)
            self.assertEqual(queue.frames, sum(map(len, reference)))
            self.assertEqual(len(queue), len(reference))

    def test_relay_fade_continuity(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_relay_fade"))
        rng = np.random.default_rng(42)
        remaining = 1200
        for size in (1, 479, 512, 512, 32):
            block = rng.uniform(-1, 1, (size, 2)).astype(np.float32)
            expected = block.copy()
            with patch.object(native_mixer, "_lib", None):
                native_mixer.relay_fade_inplace(expected, remaining, 1200)
            native_mixer.relay_fade_inplace(block, remaining, 1200)
            np.testing.assert_array_equal(block, expected)
            remaining = max(0, remaining-size)

    def test_tone_channel_selection(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_tone_loudest_channel"))
        rng = np.random.default_rng(42)
        for size in (1, 128, 441, 1024):
            a = rng.normal(size=(size, 2))
            for block in (a, a * [1, 4], a * [4, 1],
                          np.zeros_like(a), np.repeat(a[:, :1], 2, axis=1),
                          a[:, ::-1]):
                with patch.object(native_mixer, "_lib", None):
                    expected = native_mixer.tone_loudest_channel(block)
                self.assertEqual(native_mixer.tone_loudest_channel(block), expected)

    def test_tone_window_preparation(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_tone_prepare"))
        self.assertTrue(hasattr(native_mixer._lib, "srb_tone_energy"))
        rng = np.random.default_rng(42)
        for size in (1, 1764, 5292, 44100):
            window = np.hanning(size)
            for x in (rng.normal(size=size)+0.25, np.zeros(size), np.ones(size)):
                with patch.object(native_mixer, "_lib", None):
                    expected, energy = native_mixer.tone_prepare(x, window)
                actual, power = native_mixer.tone_prepare(x, window)
                np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-12)
                np.testing.assert_allclose(power, energy, rtol=1e-12, atol=1e-12)
                np.testing.assert_allclose(native_mixer.tone_energy(actual),
                                           np.dot(actual, actual), rtol=1e-12, atol=1e-12)

    def test_tone_sample_buffer_continuity(self):
        rng = np.random.default_rng(42)
        for n, hop in ((1764, 882), (5292, 2646), (44100, 4410)):
            buf = native_mixer.ToneSampleBuffer(n*2)
            reference = np.empty(0)
            for size in (1, 479, n, 2*n+13, 0, 512, n//2)*5:
                chunk = rng.normal(size=size)
                buf.append(chunk)
                reference = np.concatenate((reference, chunk))
                while len(reference) >= n:
                    np.testing.assert_array_equal(buf.window(n, hop), reference[:n])
                    reference = reference[hop:]
                self.assertEqual(len(buf), len(reference))

    def test_complete_tone_detection(self):
        from unittest.mock import patch
        from dtmf_detector import DTMFDetector
        from mf_detector import MFDetector, LowMFSequenceDetector
        sr = 44100
        def tone(freqs, seconds):
            t = np.arange(int(sr*seconds))/sr
            return sum(0.25*np.sin(2*np.pi*f*t) for f in freqs)
        silence = np.zeros(sr//2)
        cases = [
            (lambda: DTMFDetector(target_code="12"),
             np.concatenate((tone((697,1209), .3), silence, tone((697,1336), .3), silence))),
            (lambda: MFDetector(700, 900),
             np.concatenate((silence, tone((700,900), .5), silence))),
            (lambda: LowMFSequenceDetector((20,30), duration=2),
             np.concatenate((tone((20,), 3), silence, tone((30,), 3), silence))),
        ]
        for factory, signal in cases:
            def run():
                detector = factory()
                stereo = np.column_stack((signal*.1, signal)).astype(np.float32)
                return [detector.process_chunk(stereo[i:i+479])
                        for i in range(0, len(stereo), 479)]
            with patch.object(native_mixer, "_lib", None):
                expected = run()
            self.assertTrue(any(expected))
            self.assertEqual(run(), expected)

    def test_encoder_pcm_matches_fallback_bytes(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch

        source = Path(__file__).resolve().parents[1] / "stream_encoder.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        encoder = next(node for node in tree.body if getattr(node, "name", "") == "_encode_pcm_block")
        scope = {"np": np, "pcm16le": native_mixer.pcm16le,
                 "encode_broadcast_pcm16le": native_mixer.encode_broadcast_pcm16le}
        exec(compile(ast.Module(body=[encoder], type_ignores=[]), str(source), "exec"), scope)
        encode = scope[encoder.name]
        self.assertTrue(hasattr(native_mixer._lib, "srb_encoder_pcm16le"))
        rng = np.random.default_rng(42)
        blocks = [np.array([np.nan, np.inf, -np.inf, -1, 0, 1], dtype=np.float32)]
        for dtype in (np.int16, np.int32, np.int64, np.uint8, np.uint64):
            limits = np.iinfo(dtype)
            block = rng.integers(limits.min, limits.max, size=(31, 4), dtype=dtype)
            block[0, :2] = limits.min, limits.max
            blocks.extend([block, block[:, :1], block[:, ::2], block[:, 0]])
        for block in blocks:
            with patch.object(native_mixer, "_lib", None):
                expected = encode(block)
            self.assertEqual(encode(block), expected)

    def test_native_recording_queue_bounds_backlog_and_drains_on_close(self):
        import threading

        pending = native_mixer.NativeRecordingQueue(native_mixer._lib)
        stereo = np.arange(20, dtype=np.float32).reshape(-1, 2)
        pending.push(stereo[:6], 10)
        pending.push(stereo[:5], 10)
        pending.push(stereo[6:], 10)
        pending.close()
        pending.push(stereo, 100)
        block, dropped = pending.read()
        np.testing.assert_array_equal(block, stereo)
        self.assertEqual(dropped, 5)
        block, dropped = pending.read()
        self.assertEqual((len(block), dropped), (0, 0))

        empty = native_mixer.NativeRecordingQueue(native_mixer._lib)
        received = []
        entered = threading.Event()

        def drain():
            entered.set()
            block, dropped = empty.read()
            received.append((len(block), dropped))

        worker = threading.Thread(target=drain, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(1))
        empty.close()
        worker.join(1)
        self.assertEqual(received, [(0, 0)])

    def test_native_recording_writer_preserves_batch_and_split_boundaries(self):
        import ctypes
        from types import SimpleNamespace

        write_type = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_float), ctypes.c_int64)
        source = np.arange(18030 * 2, dtype=np.float32).reshape(-1, 2)
        writes = []
        failing = False

        @write_type
        def write(_, samples, frames):
            if failing:
                return frames - 1
            writes.append(np.ctypeslib.as_array(samples, shape=(frames * 2,)).copy().reshape(-1, 2))
            return frames

        handle = ctypes.cast(write, ctypes.c_void_p).value
        file = SimpleNamespace(closed=False)
        writer = native_mixer.NativeRecordingWriter(native_mixer._lib, file, 1, handle)
        self.assertEqual(writer.write(source[:100], 0, 9000), 100)
        self.assertEqual(writer.write(source, 100, 9000), 8900)
        self.assertEqual(writer.write(source, 9000, 9000), 0)
        writer.flush()
        writer.flush()
        self.assertEqual([len(block) for block in writes], [8192, 808])
        np.testing.assert_array_equal(np.concatenate(writes), source[:9000])
        next_file = native_mixer.NativeRecordingWriter(native_mixer._lib, file, 1, handle)
        self.assertEqual(next_file.write(source, 9000, None), 9030)
        next_file.flush()
        np.testing.assert_array_equal(np.concatenate(writes), source)
        failing = True
        broken = native_mixer.NativeRecordingWriter(native_mixer._lib, file, 1, handle)
        with self.assertRaises(OSError):
            broken.write(source, 0, None)
        with self.assertRaises(OSError):
            broken.flush()

    def test_native_track_reader_remaps_resamples_and_scans_across_cache_boundaries(self):
        import ctypes
        from types import SimpleNamespace

        read_type = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p,
                                     ctypes.POINTER(ctypes.c_float), ctypes.c_int64)
        seek_type = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p, ctypes.c_int64, ctypes.c_int)
        error_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
        rng = np.random.default_rng(42)
        for channels in (1, 2, 4):
            source = np.zeros((34023, channels), dtype=np.float32)
            source[325:33695] = rng.uniform(-.8, .8, source[325:33695].shape)
            state = {"position": 0}

            @read_type
            def read(_, target, count):
                block = source[state["position"]:state["position"] + count]
                ctypes.memmove(target, block.ctypes.data, block.nbytes)
                state["position"] += len(block)
                return len(block)

            @seek_type
            def seek(_, offset, mode):
                state["position"] = offset
                return offset

            @error_type
            def error(_):
                return 0

            codecs = [ctypes.cast(fn, ctypes.c_void_p).value for fn in (read, seek, error)]
            info = SimpleNamespace(samplerate=44100, channels=channels, closed=False)
            stereo = np.repeat(source, 2, axis=1) if channels == 1 else source[:, :2].copy()
            scanner = native_mixer.NativeTrackReader(native_mixer._lib, info, 1, codecs, 0, len(source), 44100)
            self.assertEqual(scanner.scan(100, .1, False, lambda: False), 300)
            self.assertEqual(scanner.scan(100, .1, True, lambda: False), 33600)
            self.assertIsNone(scanner.scan(100, .1, True, lambda: True))
            for rate in (44100, 48000, 32000):
                start, end = 297, len(source) - 219
                reader = native_mixer.NativeTrackReader(native_mixer._lib, info, 1, codecs, start, end, rate)
                trimmed = stereo[start:end]
                expected = np.empty((reader.total, 2), dtype=np.float32)
                if rate == 44100:
                    expected[:] = trimmed
                else:
                    scale = (len(trimmed) - 1) / max(1, reader.total - 1)
                    self.assertTrue(native_mixer.resample_track_into(expected, trimmed, scale))
                for pos in (0, 1000, 16000, reader.total - 777, 161, reader.total):
                    np.testing.assert_array_equal(reader.read(pos, 1024), expected[pos:pos + 1024])

    def test_deck_timeline_signals_overlap_once_and_interrupts_playback_wait(self):
        import threading
        from unittest.mock import patch

        for platform in ("win32", "linux"):
            with patch.object(native_mixer.sys, "platform", platform):
                timeline = native_mixer.DeckTimeline(1000, 1000, False, 0, threading.Event())
                paced = native_mixer.DeckTimeline(1000, 10000, True, 0, threading.Event())
                reserved = native_mixer.DeckTimeline(1000, 1000, True, .14, threading.Event())
            self.assertEqual(bool(timeline.handle), platform == "win32")
            self.assertEqual(timeline.advance(450, 5, True), (450, False))
            self.assertEqual(timeline.advance(50, 5, True), (500, True))
            self.assertEqual(timeline.advance(500, .1, True), (1000, False))
            self.assertTrue(timeline.finish())
            self.assertEqual(reserved.advance(661, .2, True), (661, True))
            reserved.stop()
            self.assertFalse(reserved.finish())

            entered = threading.Event()
            output = []

            def advance():
                entered.set()
                output.append(paced.advance(5000, 1, True))

            worker = threading.Thread(target=advance, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(1))
            paced.stop()
            worker.join(1)
            self.assertEqual(output, [None])
            self.assertFalse(paced.finish())

    def test_native_deck_preserves_ducking_and_fades_across_blocks(self):
        from unittest.mock import patch

        rng = np.random.default_rng(42)
        for curve in ("linear", "power", "log", "fast", "smooth"):
            native_duck = fallback_duck = 1.0
            pos = 0
            for frames, target in ((17, .3), (1024, .3), (25, 1.0)):
                block = rng.uniform(-1, 1, (frames, 2)).astype(np.float32)
                original = block.copy()
                args = (target, .75, pos, 1066, 90, 150, curve)
                out, native_duck = native_mixer.process_deck_audio(block, native_duck, *args)
                with patch.object(native_mixer, "_lib", None):
                    expected, fallback_duck = native_mixer.process_deck_audio(block, fallback_duck, *args)
                self.assertAlmostEqual(native_duck, fallback_duck, places=14)
                np.testing.assert_allclose(out, expected, atol=2e-7, rtol=2e-6)
                np.testing.assert_array_equal(block, original)
                pos += frames

    def test_native_programme_routing_and_ordered_mix(self):
        from itertools import product
        from unittest.mock import patch

        source_ids = ["relay", "preview", "deck_1_Principal", "deck_5_Principal B",
                      "deck_2_Sintonías", "deck_3_Auxiliar", "mic_1", "line_2", "mic_3"]
        rng = np.random.default_rng(42)
        blocks = {sid: rng.uniform(-1, 1, (17, 2)).astype(np.float32) for sid in source_ids}
        for hourly, preview, remote in product((False, True), repeat=3):
            for routes in (None, {}, {"mic_1": True, "deck_2_Sintonías": False}):
                for event in (None, "relay", "deck_5_Principal B"):
                    args = blocks, routes, hourly, preview, remote, event
                    selection = native_mixer.programme_routes(*args)
                    with patch.object(native_mixer, "_lib", None):
                        self.assertEqual(selection, native_mixer.programme_routes(*args))
                    inputs = [(blocks[sid], .7 if i % 2 else np.linspace(.2, 1, 17, dtype=np.float32)[:, None])
                              for i, sid in enumerate(selection)]
                    actual = np.zeros((17, 2), dtype=np.float32)
                    expected = actual.copy()
                    self.assertTrue(native_mixer.mix_programme(actual, inputs))
                    for block, gain in inputs:
                        expected += block * gain
                    np.testing.assert_allclose(actual, expected, atol=2e-7, rtol=2e-6)

    def test_player_fade_curves(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_player_fade"))
        rng = np.random.default_rng(42)
        for curve in ("linear", "power", "log", "fast", "smooth"):
            for pos, total, fi, fo in (
                (0, 2048, 1024, 1024),
                (512, 2048, 1800, 1800),
                (1536, 2048, 0, 1024),
                (0, 2048, 0, 0),
                (20000000, 20001024, 0, 2048),
            ):
                actual = rng.uniform(-1, 1, (512, 2)).astype(np.float32)
                expected = actual.copy()
                with patch.object(native_mixer, "_lib", None):
                    native_mixer.player_fade_inplace(expected, pos, total, fi, fo, curve)
                native_mixer.player_fade_inplace(actual, pos, total, fi, fo, curve)
                np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=2e-7)

    def test_virtual_tone_continuity(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse(Path("player.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VirtualAudio")
        ns = {"np": np, "virtual_tone": native_mixer.virtual_tone}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "player.py", "exec"), ns)
        self.assertTrue(hasattr(native_mixer._lib, "srb_virtual_tone"))
        for rate in (44100, 48000):
            for freqs in ([], [(20,), (35,)], [(697,1209), (770,1336)]):
                for zero in (True, False):
                    source = ns["VirtualAudio"](
                        dict(duration=.137, pause=.023, volume=73, freqs=freqs, zero=zero), rate)
                    with patch.object(native_mixer, "_lib", None):
                        expected = source.read(0, source.total)
                    blocks = []
                    pos = 0
                    while pos < source.total:
                        block = source.read(pos, 479 if pos % 2 == 0 else 1024)
                        blocks.append(block)
                        pos += len(block)
                    actual = np.concatenate(blocks)
                    self.assertEqual(actual.shape, (source.total, 2))
                    np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-7)
                    np.testing.assert_array_equal(actual[:,0], actual[:,1])

    def test_long_player_fade_absolute_positions(self):
        from unittest.mock import patch
        total = 44100 * 3600
        pos = total - 1024
        expected = ((total - 1 - np.arange(pos, pos+1024, dtype=np.float64))/1024).astype(np.float32)
        for lib in (native_mixer._lib, None):
            with patch.object(native_mixer, "_lib", lib):
                audio = np.ones((1024, 2), dtype=np.float32)
                native_mixer.player_fade_inplace(audio, pos, total, 0, 1024, "linear")
                np.testing.assert_array_equal(audio[:,0], expected)
                np.testing.assert_array_equal(audio[:,1], expected)
                self.assertEqual(audio[-1,0], 0)
                self.assertTrue(np.all(np.diff(audio[:,0]) < 0))

    def test_master_bus_independent_queues(self):
        import ast, os, threading, logging
        from pathlib import Path
        from unittest.mock import patch
        from audio_buffer import AudioChunkBuffer
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in
                   ("submit_audio", "_pop_frames", "clear_source")]
        ns = dict(np=np, os=os, logging=logging, NativeAudioQueue=native_mixer.NativeAudioQueue,
                  AudioChunkBuffer=AudioChunkBuffer, ensure_stereo_float32=lambda x:x)
        exec(compile(ast.Module(body=methods, type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {n.name:ns[n.name] for n in methods})
        for enabled in ("0", "1"):
            with patch.dict(os.environ, {"SRB_NATIVE_LOCAL_QUEUE":enabled}):
                bus = Bus()
                bus.sample_rate, bus.block_size = 44100, 128
                bus._lock = threading.Lock()
                bus._sources, bus._dry = {}, {}
                bus._variants = {"none":{}, "delay":{}, "reverb":{}}
                bus._remote_primed, bus._remote_last_sample = set(), {}
                sid = "mic_1"
                expected = np.arange(600, dtype=np.float32).reshape(300,2)/1000
                for chunk in (expected[:77], expected[77:211], expected[211:]):
                    bus.submit_audio(sid, chunk, dry=chunk*0.5, variants={"delay":chunk*0.25})
                for store, gain in ((bus._sources,1), (bus._dry,.5), (bus._variants["delay"],.25)):
                    buf = store[sid]
                    self.assertIsInstance(buf, native_mixer.NativeAudioQueue if enabled=="1" else AudioChunkBuffer)
                    actual = np.concatenate([bus._pop_frames(buf) for _ in range(3)])
                    np.testing.assert_array_equal(actual[:300], expected*gain)
                    np.testing.assert_array_equal(actual[300:], 0)
                bus.clear_source(sid)
                self.assertNotIn(sid, bus._sources)
                self.assertNotIn(sid, bus._dry)
                self.assertNotIn(sid, bus._variants["delay"])

    def test_physical_output_queue_drops_are_isolated_per_output(self):
        import ast, queue
        from pathlib import Path
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_queue_physical_output")
        ns = {"queue": queue}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_queue_physical_output": ns["_queue_physical_output"]})
        bus = Bus()
        bus._physical_queues = {
            "master1": queue.Queue(maxsize=1),
            "master2": queue.Queue(maxsize=1),
            "monitor": queue.Queue(maxsize=1),
        }
        bus._physical_queue_drops = {name: 0 for name in bus._physical_queues}
        bus._output_stats = {
            name: {'underflow': 0, 'overflow': 0, 'driver': 0, 'queue_drops': 0}
            for name in bus._physical_queues
        }

        first_old = np.full((4, 2), 0.1, dtype=np.float32)
        first_new = np.full((4, 2), 0.2, dtype=np.float32)
        second = np.full((4, 2), 0.7, dtype=np.float32)
        monitor = np.full((4, 2), 0.9, dtype=np.float32)
        bus._queue_physical_output("master1", first_old)
        bus._queue_physical_output("master1", first_new)
        bus._queue_physical_output("master2", second)
        bus._queue_physical_output("monitor", monitor)

        # Sustained saturation on one output must not affect the other queues.
        latest = first_new
        for index in range(100):
            latest = np.full((4, 2), index / 100.0, dtype=np.float32)
            bus._queue_physical_output("master1", latest)

        self.assertIs(bus._physical_queues["master1"].get_nowait(), latest)
        self.assertIs(bus._physical_queues["master2"].get_nowait(), second)
        self.assertIs(bus._physical_queues["monitor"].get_nowait(), monitor)
        self.assertEqual(
            bus._physical_queue_drops,
            {"master1": 101, "master2": 0, "monitor": 0},
        )
        self.assertEqual(
            {name: stats["queue_drops"] for name, stats in bus._output_stats.items()},
            {"master1": 101, "master2": 0, "monitor": 0},
        )

    def test_portaudio_callback_preserves_partial_blocks_across_frame_sizes(self):
        import ast, queue
        from pathlib import Path
        from types import SimpleNamespace
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        output = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_output")
        callback = next(
            n for n in ast.walk(output)
            if isinstance(n, ast.FunctionDef) and n.name == "callback"
        )
        factory = ast.FunctionDef(
            name="make_callback",
            args=ast.arguments(posonlyargs=[], args=[
                ast.arg(arg="q"), ast.arg(arg="stats")
            ], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=[
                ast.Assign(targets=[ast.Name(id="pending", ctx=ast.Store())],
                           value=ast.Call(func=ast.Attribute(value=ast.Name(id="np", ctx=ast.Load()), attr="empty", ctx=ast.Load()),
                                          args=[ast.Tuple(elts=[ast.Constant(0), ast.Constant(2)], ctx=ast.Load())],
                                          keywords=[ast.keyword(arg="dtype", value=ast.Attribute(value=ast.Name(id="np", ctx=ast.Load()), attr="float32", ctx=ast.Load()))])),
                ast.Assign(targets=[ast.Name(id="pending_pos", ctx=ast.Store())], value=ast.Constant(0)),
                callback,
                ast.Return(value=ast.Name(id="callback", ctx=ast.Load())),
            ],
            decorator_list=[],
        )
        ns = {"np": np, "queue": queue}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[factory], type_ignores=[])),
                     "main_app.py", "exec"), ns)
        q = queue.Queue()
        first = np.arange(14, dtype=np.float32).reshape(7, 2)
        second = np.arange(14, 26, dtype=np.float32).reshape(6, 2)
        q.put(first)
        q.put(second)
        stats = {"driver": 0, "underflow": 0}
        callback = ns["make_callback"](q, stats)
        status = SimpleNamespace(output_underflow=False)

        out1 = np.empty((3, 2), dtype=np.float32)
        callback(out1, 3, None, status)
        np.testing.assert_array_equal(out1, first[:3])

        out2 = np.empty((6, 2), dtype=np.float32)
        callback(out2, 6, None, status)
        np.testing.assert_array_equal(out2, np.concatenate((first[3:], second[:2])))

        out3 = np.full((6, 2), -1, dtype=np.float32)
        callback(out3, 6, None, status)
        np.testing.assert_array_equal(out3[:4], second[2:])
        np.testing.assert_array_equal(out3[4:], 0)
        self.assertEqual(stats["underflow"], 1)

        # A driver-reported underflow is tracked independently from an empty queue.
        recovery = np.full((2, 2), 0.5, dtype=np.float32)
        q.put(recovery)
        status.output_underflow = True
        out4 = np.empty((2, 2), dtype=np.float32)
        callback(out4, 2, None, status)
        np.testing.assert_array_equal(out4, recovery)
        self.assertEqual(stats["driver"], 1)
        self.assertEqual(stats["underflow"], 1)

    def test_native_playback_retains_partial_head_on_overflow(self):
        import queue

        playback = native_mixer.NativePlaybackQueue(capacity=1)
        first = np.arange(10, dtype=np.float32).reshape(5, 2)
        second = np.arange(10, 14, dtype=np.float32).reshape(2, 2)
        playback.put_nowait(first)
        with self.assertRaises(queue.Full):
            playback.put_nowait(second)
        prefix = np.empty((2, 2), dtype=np.float32)
        self.assertEqual(playback.render(prefix), 2)
        np.testing.assert_array_equal(prefix, first[:2])
        playback.put_nowait(second)
        with self.assertRaises(queue.Full):
            playback.put_nowait(first)
        out = np.empty((7, 2), dtype=np.float32)
        self.assertEqual(playback.render(out), 5)
        np.testing.assert_array_equal(out[:5], np.concatenate((first[2:], second)))
        np.testing.assert_array_equal(out[5:], 0)

    @staticmethod
    def _portaudio_callback_test_driver():
        import ctypes
        from types import SimpleNamespace

        callback_type = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
        )
        ffi = SimpleNamespace(cast=lambda signature, ptr: (
            callback_type(ptr) if signature == "PaStreamCallback*" else ctypes.c_void_p(ptr)
        ))
        return SimpleNamespace(_StreamBase=SimpleNamespace, _ffi=ffi)

    def test_native_blocking_portaudio_keeps_mono_left_and_reports_underflows(self):
        import ctypes
        from types import SimpleNamespace
        from unittest.mock import patch

        callback_type = ctypes.CFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
        )
        source = np.arange(14, dtype=np.float32).reshape(7, 2)
        for channels in (1, 2):
            received = []

            @callback_type
            def write(handle, samples, frames):
                pcm = ctypes.cast(samples, ctypes.POINTER(ctypes.c_float))
                received.append((handle, np.ctypeslib.as_array(pcm, shape=(frames * channels,)).copy()))
                return -9980 if len(received) == 1 else 0

            def check(result):
                self.assertEqual(result, 0)

            address = ctypes.cast(write, ctypes.c_void_p).value
            ffi = SimpleNamespace(cast=lambda _, value: value)
            lib = SimpleNamespace(paOutputUnderflowed=-9980, Pa_WriteStream=address)
            sd = SimpleNamespace(_ffi=ffi, _lib=lib, _check=check)
            with patch.object(native_mixer.sys, "platform", "win32"):
                output = native_mixer.NativeBlockingOutput.open(sd, SimpleNamespace(_ptr=9), channels)
            self.assertTrue(output.write(source))
            self.assertFalse(output.write(source))
            for handle, pcm in received:
                self.assertEqual(handle, 9)
                np.testing.assert_array_equal(pcm, source[:, :channels].ravel())

    def test_native_encoder_queue_drops_pending_blocks_and_wakes_feeder(self):
        import queue
        import threading

        pending = native_mixer.NativeEncoderQueue(2)
        with self.assertRaises(queue.Empty):
            pending.get(timeout=0)
        pending.push(b"\x00first")
        borrowed = pending.get(timeout=0)
        pending.push(b"discarded")
        pending.push(b"second\x00")
        pending.push(b"third")
        self.assertEqual(bytes(borrowed), b"\x00first")
        self.assertEqual(bytes(pending.get(timeout=0)), b"second\x00")
        self.assertEqual(bytes(pending.get(timeout=0)), b"third")

        received = []
        started = threading.Event()

        def feed():
            started.set()
            received.append(pending.get(timeout=4))

        feeder = threading.Thread(target=feed)
        feeder.start()
        self.assertTrue(started.wait(1))
        pending.close()
        feeder.join(1)
        self.assertEqual(received, [None])
        pending.push(b"stale")
        self.assertIsNone(pending.get(timeout=0))
        replacement = native_mixer.NativeEncoderQueue(2)
        replacement.push(b"new session")
        self.assertEqual(bytes(replacement.get(timeout=0)), b"new session")

    def test_native_encoder_pump_handles_partial_and_failed_writes(self):
        import ctypes

        write_type = ctypes.CFUNCTYPE(
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        )
        pump = native_mixer._lib.srb_encoder_queue_pump
        pump.argtypes = [ctypes.c_void_p, ctypes.c_void_p, write_type]
        pump.restype = ctypes.c_int
        blocks = (b"partial\x00", b"second", b"third")
        for fail in (False, True):
            pending = native_mixer.NativeEncoderQueue(4)
            for block in blocks:
                pending.push(block)
            transferred = bytearray()

            @write_type
            def write(_, data, count):
                if fail and transferred:
                    return 0
                written = min(count, 3)
                transferred.extend(ctypes.string_at(data, written))
                if len(transferred) == sum(map(len, blocks)):
                    pending.close()
                return written

            self.assertEqual(pump(pending.handle, None, write), int(not fail))
            expected = blocks[0][:3] if fail else b"".join(blocks)
            self.assertEqual(transferred, expected)
            pending.close()

    def test_reconnect_loop_preserves_an_inflight_wakeup_and_stops_per_generation(self):
        import threading
        from unittest.mock import patch

        for platform in ("win32", "linux"):
            with patch.object(native_mixer.sys, "platform", platform):
                loop = native_mixer.EncoderReconnectLoop()
                replacement = native_mixer.EncoderReconnectLoop()
            self.assertEqual(bool(loop.handle), platform == "win32")
            entered = threading.Event()
            resume = threading.Event()
            second = threading.Event()
            calls = []

            def scan():
                calls.append(len(calls))
                if len(calls) == 1:
                    entered.set()
                    resume.wait(2)
                else:
                    second.set()
                    loop.signal(stop=True)

            worker = threading.Thread(target=loop.run, args=(scan, 20000), daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                loop.signal()
                resume.set()
                self.assertTrue(second.wait(2))
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(calls, [0, 1])
                self.assertTrue(loop.stopped())
                self.assertFalse(replacement.stopped())
                loop.signal()
                loop.run(lambda: self.fail("A stopped generation must not scan"), 0)
            finally:
                resume.set()
                loop.signal(stop=True)
                worker.join(2)

    def test_remote_retry_stops_single_attempt_and_interrupts_trust_wait(self):
        import threading
        from unittest.mock import patch

        Retry = native_mixer.RemoteRetryLoop
        for platform in ("win32", "linux"):
            with patch.object(native_mixer.sys, "platform", platform):
                single, regular, parked = Retry(), Retry(), Retry()
            self.assertEqual(single._run is not None, platform == "win32")
            calls = []
            single.run(lambda: calls.append("direct") or Retry.DIRECT_TRUST,
                       single_attempt=True, trust_ms=0)
            self.assertEqual(calls, ["direct"])
            states = [Retry.RETRY, Retry.CONNECTED, Retry.DIRECT_TRUST, Retry.TRUST, Retry.STOP]
            attempts = iter(states)
            trace = []

            def step():
                state = next(attempts)
                trace.append(state)
                return state

            regular.run(step, initial_ms=0, maximum_ms=0, trust_ms=0)
            self.assertEqual(trace, states)

            entered = threading.Event()
            visits = []

            def wait_for_trust():
                visits.append("trust")
                entered.set()
                return Retry.TRUST

            worker = threading.Thread(target=parked.run, args=(wait_for_trust,), daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                parked.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(visits, ["trust"])
            finally:
                parked.set()
                worker.join(2)

    def test_native_encoder_status_handles_fragmented_icecast_and_shoutcast(self):
        import ctypes

        reader_type = ctypes.CFUNCTYPE(
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        )
        parse = native_mixer._lib.srb_encoder_response
        parse.argtypes = [ctypes.c_void_p, reader_type, ctypes.c_int]
        parse.restype = ctypes.c_int
        cases = (
            (False, (b"HT", b"TP/1.0 2", b"00 OK\r", b"\nIce-Public: 1"), 200),
            (False, (b"ICE/1.0 403 Forbidden\r\n",), 403),
            (False, (b"HTTP/1.0 2000 Invalid\n",), -1),
            (False, (b"garbage\nHTTP/1.0 200 OK\n",), -1),
            (False, (b"HTTP/1.0",), -1),
            (True, (b"O", b"K", b"2\r\n"), 200),
            (True, (b"DENIED\r\nOK2",), -1),
            (True, (), -1),
        )
        for shoutcast, chunks, expected in cases:
            source = iter(chunks)

            @reader_type
            def read(_, target, capacity):
                chunk = next(source, b"")
                ctypes.memmove(target, chunk, len(chunk))
                return len(chunk)

            self.assertEqual(parse(None, read, shoutcast), expected)

    def test_encoded_pump_only_observes_fully_sent_blocks(self):
        import ctypes
        import queue

        reader_type = ctypes.CFUNCTYPE(
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        )
        pump = native_mixer._lib.srb_encoded_pump
        pump.argtypes = [ctypes.c_void_p, reader_type, ctypes.c_void_p, reader_type,
                         native_mixer._EncodedObserver]
        pump.restype = ctypes.c_int
        for fail in (False, True):
            pending = native_mixer.NativeEncoderQueue(1)
            blocks = (b"encoded\x00audio", b"second", b"third")
            source = iter(blocks)
            transferred = bytearray()
            monitor_overflow = []

            @reader_type
            def read(_, address, size):
                block = next(source, b"")
                ctypes.memmove(address, block, len(block))
                return len(block)

            @reader_type
            def send(_, address, size):
                if fail and len(transferred) >= len(blocks[0]) + 2:
                    return 0
                taken = min(size, 2)
                transferred.extend(ctypes.string_at(address, taken))
                return taken

            @native_mixer._EncodedObserver
            def observe(address, size):
                try:
                    pending.push_monitor(address, size)
                except queue.Full:
                    monitor_overflow.append(ctypes.string_at(address, size))
                return True

            self.assertEqual(pump(None, read, None, send, observe), -1 if fail else 1)
            self.assertEqual(bytes(pending.get(timeout=0)), blocks[0])
            self.assertEqual(monitor_overflow, [] if fail else list(blocks[1:]))
            expected = blocks[0] + blocks[1][:2] if fail else b"".join(blocks)
            self.assertEqual(transferred, expected)

    def test_native_relay_pipe_pump_reassembles_pcm_without_padding_eof(self):
        import ctypes
        import queue

        pending = native_mixer.NativeRelayBuffer(3, 3)
        samples = np.arange(12, dtype="<f4").reshape(6, 2)
        wire = bytearray(samples.tobytes() + b"partial")
        receive_type = ctypes.CFUNCTYPE(
            ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        )

        @receive_type
        def receive(pipe, address, capacity):
            data = bytes(wire[:min(5, capacity)])
            del wire[:len(data)]
            ctypes.memmove(address, data, len(data))
            return len(data)

        pump = native_mixer._lib.srb_relay_pump
        pump.argtypes = [ctypes.c_void_p, ctypes.c_void_p, receive_type]
        pump.restype = ctypes.c_int
        self.assertEqual(pump(pending.handle, None, receive), 1)
        np.testing.assert_array_equal(pending.get(timeout=0), samples[:3])
        np.testing.assert_array_equal(pending.get(timeout=0), samples[3:])
        with self.assertRaises(queue.Empty):
            pending.get(timeout=0)

    def test_native_relay_buffer_preserves_fifo_and_wakes_writer_on_close(self):
        import queue
        import threading

        buf = native_mixer.NativeRelayBuffer(3, 2)
        source = np.arange(6, dtype=np.float32).reshape(3, 2)
        buf.put(source, timeout=0)
        buf.put(source + 10, timeout=0)
        with self.assertRaises(queue.Full):
            buf.put(source + 20, timeout=0)
        np.testing.assert_array_equal(buf.get(timeout=0), source)
        buf.put(source + 20, timeout=0)
        started = threading.Event()
        stopped = threading.Event()

        def wait_for_space():
            started.set()
            try:
                buf.put(source, timeout=2)
            except EOFError:
                stopped.set()

        producer = threading.Thread(target=wait_for_space)
        producer.start()
        self.assertTrue(started.wait(1))
        buf.close()
        producer.join(1)
        self.assertTrue(stopped.is_set())
        np.testing.assert_array_equal(buf.get(timeout=0), source + 10)
        np.testing.assert_array_equal(buf.get(timeout=0), source + 20)
        self.assertTrue(buf.empty())
        with self.assertRaises(queue.Empty):
            buf.get(timeout=0)

    def test_native_portaudio_callback_renders_and_counts_underflows(self):
        sd = self._portaudio_callback_test_driver()
        playback = native_mixer.NativePlaybackQueue(capacity=2)
        stream = playback.open_portaudio_stream(sd, channels=2, dtype="float32")
        self.assertEqual(stream.kind, "output")
        source = np.arange(6, dtype=np.float32).reshape(3, 2)
        playback.put_nowait(source)
        out = np.empty((4, 2), dtype=np.float32)
        self.assertEqual(stream.callback(None, out.ctypes.data, len(out), None, 4, stream.userdata), 0)
        np.testing.assert_array_equal(out[:3], source)
        np.testing.assert_array_equal(out[3:], 0)
        stats = {"underflow": 0, "driver": 0}
        playback.update_stats(stats)
        playback.update_stats(stats)
        self.assertEqual(stats, {"underflow": 1, "driver": 1})

    def test_native_portaudio_capture_and_monitor_callbacks(self):
        sd = self._portaudio_callback_test_driver()
        capture = native_mixer.NativeCaptureQueue(channels=2, capacity=2)
        stream = capture.open_portaudio_stream(sd, channels=2, dtype="float32")
        self.assertTrue(capture.native_stream)
        self.assertEqual(stream.kind, "input")
        blocks = [np.full((frames, 2), frames, dtype=np.float32) for frames in (2, 9000, 3)]
        for block in blocks:
            self.assertEqual(stream.callback(block.ctypes.data, None, len(block), None, 0,
                                             stream.userdata), 0)
        capture.wait()
        np.testing.assert_array_equal(capture.popleft(), blocks[1])
        np.testing.assert_array_equal(capture.popleft(), blocks[2])
        capture.interrupt()
        capture.wait()
        self.assertFalse(len(capture))

        for channels in (1, 2):
            monitor = native_mixer.NativeCaptureQueue(channels=2)
            stream = monitor.open_monitor_stream(sd, channels=channels, dtype="float32")
            self.assertEqual(stream.kind, "output")
            source = np.arange(6, dtype=np.float32).reshape(3, 2)
            monitor.append(source)
            first = np.empty((1, channels), dtype=np.float32)
            tail = np.empty((3, channels), dtype=np.float32)
            for out in (first, tail):
                self.assertEqual(stream.callback(None, out.ctypes.data, len(out), None, 0,
                                                 stream.userdata), 0)
            expected = source if channels == 2 else source.mean(axis=1, keepdims=True)
            np.testing.assert_array_equal(first, expected[:1])
            np.testing.assert_array_equal(tail[:2], expected[1:])
            np.testing.assert_array_equal(tail[2:], 0)

    def test_physical_output_queues_preserve_fifo_without_saturation(self):
        import ast, queue
        from pathlib import Path
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_queue_physical_output")
        ns = {"queue": queue}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_queue_physical_output": ns["_queue_physical_output"]})
        bus = Bus()
        names = ("master1", "master2", "monitor")
        bus._physical_queues = {name: queue.Queue(maxsize=8) for name in names}
        bus._physical_queue_drops = {name: 0 for name in names}
        bus._output_stats = {
            name: {"underflow": 0, "overflow": 0, "driver": 0, "queue_drops": 0}
            for name in names
        }
        expected = {}
        for index in range(6):
            for name_index, name in enumerate(names):
                block = np.full((4, 2), index + name_index / 10, dtype=np.float32)
                expected.setdefault(name, []).append(block)
                bus._queue_physical_output(name, block)

        for name in names:
            actual = [bus._physical_queues[name].get_nowait() for _ in range(6)]
            for got, want in zip(actual, expected[name]):
                self.assertIs(got, want)
            self.assertEqual(bus._physical_queue_drops[name], 0)
            self.assertEqual(bus._output_stats[name]["queue_drops"], 0)

    def test_physical_output_queues_remain_bounded_during_long_run(self):
        import ast, queue
        from pathlib import Path
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_queue_physical_output")
        ns = {"queue": queue}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_queue_physical_output": ns["_queue_physical_output"]})
        bus = Bus()
        names = ("master1", "master2", "monitor")
        bus._physical_queues = {name: queue.Queue(maxsize=3) for name in names}
        bus._physical_queue_drops = {name: 0 for name in names}
        bus._output_stats = {
            name: {"underflow": 0, "overflow": 0, "driver": 0, "queue_drops": 0}
            for name in names
        }

        final_blocks = {}
        for index in range(10000):
            for output_index, name in enumerate(names):
                block = np.full((2, 2), index + output_index / 10, dtype=np.float32)
                bus._queue_physical_output(name, block)
                self.assertLessEqual(bus._physical_queues[name].qsize(), 3)
                if index >= 9997:
                    final_blocks.setdefault(name, []).append(block)

        for name in names:
            q = bus._physical_queues[name]
            self.assertEqual(q.qsize(), 3)
            for expected in final_blocks[name]:
                self.assertIs(q.get_nowait(), expected)
            self.assertEqual(bus._physical_queue_drops[name], 9997)
            self.assertEqual(bus._output_stats[name]["queue_drops"], 9997)

    def test_physical_output_queues_interleaved_stress(self):
        import ast, queue, random
        from pathlib import Path
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_queue_physical_output")
        ns = {"queue": queue}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {"_queue_physical_output": ns["_queue_physical_output"]})
        bus = Bus()
        names = ("master1", "master2", "monitor")
        bus._physical_queues = {name: queue.Queue(maxsize=2) for name in names}
        bus._physical_queue_drops = {name: 0 for name in names}
        bus._output_stats = {
            name: {"underflow": 0, "overflow": 0, "driver": 0, "queue_drops": 0}
            for name in names
        }
        blocks = {name: [] for name in names}
        schedule = [name for name in names for _ in range(250)]
        random.Random(7319).shuffle(schedule)
        for sequence, name in enumerate(schedule):
            block = np.full((8, 2), sequence / 1000.0, dtype=np.float32)
            blocks[name].append(block)
            bus._queue_physical_output(name, block)

        for name in names:
            q = bus._physical_queues[name]
            self.assertEqual(q.qsize(), 2)
            self.assertIs(q.get_nowait(), blocks[name][-2])
            self.assertIs(q.get_nowait(), blocks[name][-1])
            expected_drops = len(blocks[name]) - 2
            self.assertEqual(bus._physical_queue_drops[name], expected_drops)
            self.assertEqual(bus._output_stats[name]["queue_drops"], expected_drops)

    def test_master_bus_remote_priming_and_recovery(self):
        import ast, os, threading, logging
        from pathlib import Path
        from unittest.mock import patch
        from audio_buffer import AudioChunkBuffer
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in
                   ("submit_audio", "_pop_remote_frames", "clear_source")]
        ns = dict(np=np, os=os, logging=logging, NativeAudioQueue=native_mixer.NativeAudioQueue,
                  AudioChunkBuffer=AudioChunkBuffer, ensure_stereo_float32=lambda x:x,
                  native_resample_stereo=native_mixer.resample_stereo,
                  remote_jitter_plan=native_mixer.remote_jitter_plan,
                  duck_envelope=native_mixer.duck_envelope, remote_fade=native_mixer.remote_fade)
        exec(compile(ast.Module(body=methods, type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {n.name:ns[n.name] for n in methods})
        outputs = []
        for enabled in ("0", "1"):
            with patch.dict(os.environ, {"SRB_NATIVE_QUEUE":enabled}):
                bus = Bus()
                bus.sample_rate, bus.block_size = 48000, 480
                bus._lock = threading.Lock()
                bus._sources, bus._dry, bus._variants = {}, {}, {}
                bus._remote_primed, bus._remote_last_sample = set(), {}
                sid = "remote:1"
                chunk = np.full((480,2), .5, dtype=np.float32)
                bus.submit_audio(sid, chunk, 48000)
                buf = bus._sources[sid]
                self.assertIsNone(bus._pop_remote_frames(sid, buf))
                for _ in range(19):
                    bus.submit_audio(sid, chunk, 48000)
                self.assertNotIn(sid, bus._dry)
                first = bus._pop_remote_frames(sid, buf)
                self.assertEqual(first.shape, (480,2))
                self.assertEqual(first[0,0], 0)
                self.assertAlmostEqual(float(first[-1,0]), .5)
                self.assertLess(buf.frames, 9600-480)
                blocks = [first]
                for _ in range(30):
                    block = bus._pop_remote_frames(sid, buf)
                    if block is None:
                        break
                    blocks.append(block)
                self.assertNotIn(sid, bus._remote_primed)
                self.assertNotIn(sid, bus._remote_last_sample)
                self.assertEqual(blocks[-1][-1,0], 0)
                for _ in range(20):
                    bus.submit_audio(sid, chunk, 48000)
                recovered = bus._pop_remote_frames(sid, buf)
                self.assertEqual(recovered[0,0], 0)
                self.assertAlmostEqual(float(recovered[-1,0]), .5)
                outputs.append(np.concatenate(blocks+[recovered]))
                bus.clear_source(sid)
                self.assertNotIn(sid, bus._sources)
                self.assertNotIn(sid, bus._remote_primed)
        np.testing.assert_allclose(outputs[0], outputs[1], atol=1e-7)

    def test_remote_receivers_feed_independent_physical_outputs(self):
        import ast, os, queue, threading, logging
        from pathlib import Path
        from unittest.mock import patch
        from audio_buffer import AudioChunkBuffer
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        names = ("submit_audio", "_pop_remote_frames", "clear_source", "_queue_physical_output")
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        ns = dict(np=np, os=os, queue=queue, threading=threading, logging=logging,
                  NativeAudioQueue=native_mixer.NativeAudioQueue,
                  AudioChunkBuffer=AudioChunkBuffer, ensure_stereo_float32=lambda x:x,
                  native_resample_stereo=native_mixer.resample_stereo,
                  remote_jitter_plan=native_mixer.remote_jitter_plan,
                  duck_envelope=native_mixer.duck_envelope, remote_fade=native_mixer.remote_fade)
        exec(compile(ast.Module(body=methods, type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {n.name: ns[n.name] for n in methods})
        for enabled in ("0", "1"):
            with patch.dict(os.environ, {"SRB_NATIVE_QUEUE": enabled}):
                bus = Bus()
                bus.sample_rate, bus.block_size = 48000, 480
                bus._lock = threading.Lock()
                bus._sources, bus._dry, bus._variants = {}, {}, {}
                bus._remote_primed, bus._remote_last_sample = set(), {}
                output_names = ("master1", "master2", "monitor")
                bus._physical_queues = {name: queue.Queue(maxsize=2) for name in output_names}
                bus._physical_queue_drops = {name: 0 for name in output_names}
                bus._output_stats = {
                    name: {"underflow": 0, "overflow": 0, "driver": 0, "queue_drops": 0}
                    for name in output_names
                }
                sources = {"remote:1": 0.1, "remote:2": 0.4, "remote:3": 0.8}
                for sid, amplitude in sources.items():
                    chunk = np.full((480, 2), amplitude, dtype=np.float32)
                    for _ in range(20):
                        bus.submit_audio(sid, chunk, 48000)

                received = {}
                for sid, output in zip(sources, output_names):
                    block = bus._pop_remote_frames(sid, bus._sources[sid])
                    self.assertIsNotNone(block)
                    received[output] = block.copy()
                    bus._queue_physical_output(output, block)

                for output in output_names:
                    queued = bus._physical_queues[output].get_nowait()
                    np.testing.assert_array_equal(queued, received[output])
                    self.assertEqual(bus._physical_queue_drops[output], 0)
                    self.assertEqual(bus._output_stats[output]["queue_drops"], 0)

                # Refill each output, then clear one receiver. Output queues
                # belong to their physical destinations and must remain untouched.
                markers = {}
                for output in output_names:
                    markers[output] = np.full((480, 2), -0.25, dtype=np.float32)
                    bus._queue_physical_output(output, markers[output])
                bus.clear_source("remote:2")
                for output in output_names:
                    self.assertIs(bus._physical_queues[output].get_nowait(), markers[output])
                    self.assertEqual(bus._physical_queue_drops[output], 0)

    def test_multiple_remote_receivers_mix_buffers_independently(self):
        import ast, os, threading, logging
        from pathlib import Path
        from unittest.mock import patch
        from audio_buffer import AudioChunkBuffer
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BroadcastMasterBus")
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in
                   ("submit_audio", "_pop_remote_frames", "clear_source")]
        ns = dict(np=np, os=os, logging=logging, NativeAudioQueue=native_mixer.NativeAudioQueue,
                  AudioChunkBuffer=AudioChunkBuffer, ensure_stereo_float32=lambda x:x,
                  native_resample_stereo=native_mixer.resample_stereo,
                  remote_jitter_plan=native_mixer.remote_jitter_plan,
                  duck_envelope=native_mixer.duck_envelope, remote_fade=native_mixer.remote_fade)
        exec(compile(ast.Module(body=methods, type_ignores=[]), "main_app.py", "exec"), ns)
        Bus = type("TestBus", (), {n.name: ns[n.name] for n in methods})
        for enabled in ("0", "1"):
            with patch.dict(os.environ, {"SRB_NATIVE_QUEUE": enabled}):
                bus = Bus()
                bus.sample_rate, bus.block_size = 48000, 480
                bus._lock = threading.Lock()
                bus._sources, bus._dry, bus._variants = {}, {}, {}
                bus._remote_primed, bus._remote_last_sample = set(), {}
                sources = {
                    "remote:1": 0.1,
                    "remote:2": 0.4,
                    "remote:3": 0.8,
                }
                for sid, amplitude in sources.items():
                    chunk = np.full((480, 2), amplitude, dtype=np.float32)
                    for _ in range(20):
                        bus.submit_audio(sid, chunk, 48000)

                first_blocks = {}
                for sid in sources:
                    buf = bus._sources[sid]
                    block = bus._pop_remote_frames(sid, buf)
                    self.assertIsNotNone(block)
                    first_blocks[sid] = block.copy()
                for sid, amplitude in sources.items():
                    block = first_blocks[sid]
                    self.assertEqual(block.shape, (480, 2))
                    self.assertGreaterEqual(float(block.max()), amplitude - 1e-6)
                    self.assertLessEqual(float(block.max()), amplitude + 1e-6)

                # Draining one receiver must not consume or clear another receiver.
                bus.clear_source("remote:2")
                self.assertNotIn("remote:2", bus._sources)
                for sid in ("remote:1", "remote:3"):
                    self.assertIn(sid, bus._sources)
                    next_block = bus._pop_remote_frames(sid, bus._sources[sid])
                    self.assertIsNotNone(next_block)
                    self.assertAlmostEqual(float(next_block.max()), sources[sid], places=6)

    def test_one_pole_lowpass_continuity(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        method = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                      and n.name == "_fast_one_pole_lowpass")
        ns = dict(np=np, HAS_SCIPY=False, one_pole_lowpass=native_mixer.one_pole_lowpass)
        exec(compile(ast.Module(body=[method], type_ignores=[]), "main_app.py", "exec"), ns)
        filt = ns[method.name]
        rng = np.random.default_rng(42)
        audio = rng.uniform(-1,1,(1024,2)).astype(np.float32)
        audio[:,1] = 0
        for alpha in (.001,.1,.8,.9998):
            state = np.array([.25,0.], dtype=np.float64)
            reference = []
            for frame in audio:
                state = alpha*frame.astype(np.float64)+(1-alpha)*state
                reference.append(state.copy())
            expected = np.asarray(reference, dtype=np.float32)
            for lib in (native_mixer._lib, None):
                with patch.object(native_mixer, "_lib", lib):
                    state = np.array([.25,0.], dtype=np.float64)
                    outputs = []
                    for block in (audio[:17],audio[17:511],audio[511:]):
                        out,state = filt(block,alpha,state)
                        outputs.append(out)
                    np.testing.assert_allclose(np.concatenate(outputs),expected,atol=2e-7)
                    np.testing.assert_allclose(state,reference[-1],atol=1e-12)

    def test_modulated_delay_ring_effect_continuity(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse((Path(__file__).resolve().parents[1] / "main_app.py").read_text(encoding="utf-8"))
        classes = [n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name in ("StereoChorusEffect", "StereoFlangerEffect")]
        ns = dict(np=np, ensure_stereo_float32=lambda x:x,
                  modulated_delay=native_mixer.modulated_delay,
                  modulated_delay_ring=native_mixer.modulated_delay_ring)
        exec(compile(ast.Module(body=classes, type_ignores=[]), "main_app.py", "exec"), ns)
        rng = np.random.default_rng(2026)
        lib = native_mixer._lib
        for cls in classes:
            for sr in (44100,48000):
                ref, actual = ns[cls.name](sr), ns[cls.name](sr)
                ref.enabled = actual.enabled = True
                for i,n in enumerate((17,480,4096,1,960,127,8192,480)):
                    block = rng.uniform(-1,1,(n,2)).astype(np.float32)
                    with patch.object(native_mixer,"_lib",None):
                        expected = ref.process(block)
                    with patch.object(native_mixer,"_lib",None if i in (3,6) else lib):
                        out = actual.process(block)
                    np.testing.assert_allclose(out,expected,atol=3e-7,rtol=1e-6)
                    np.testing.assert_allclose(np.roll(actual._history,-actual._cursor,axis=0),ref._history,atol=0)
                    self.assertAlmostEqual(actual._phase,ref._phase,places=12)

    def test_complete_reverb_native_accumulation(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse(Path("rever.py").read_text(encoding="utf-8"))
        classes = [n for n in tree.body if isinstance(n, ast.ClassDef)
                   and n.name in ("AllPassFilter", "CombFilter", "StereoReverbEffect")]
        ns = dict(np=np, _HAS_SCIPY=False)
        for name in ("reverb_allpass_into", "reverb_comb_into", "reverb_comb_accumulate",
                     "reverb_predelay", "reverb_mix", "process_reverb"):
            ns[name] = getattr(native_mixer,name)
        exec(compile(ast.Module(body=classes,type_ignores=[]),"rever.py","exec"),ns)
        lib = native_mixer._lib
        for sr in (44100,48000):
            ref, actual = [ns["StereoReverbEffect"](sr) for _ in range(2)]
            ref.enabled = actual.enabled = True
            tail_peak = 0.0
            for i,n in enumerate([480,17,2048,4096]+[1024]*20):
                block = np.zeros((n,2),dtype=np.float32)
                if i == 0:
                    block[0] = [.8,.4]
                with patch.object(native_mixer,"_lib",None):
                    expected = ref.process(block)
                with patch.object(native_mixer,"_lib",lib):
                    out = actual.process(block)
                np.testing.assert_allclose(out,expected,atol=2e-6,rtol=2e-5)
                self.assertTrue(np.isfinite(out).all())
                if i > 3:
                    tail_peak = max(tail_peak,float(np.max(np.abs(out))))
            self.assertGreater(tail_peak,0)
            for a,b in zip(actual.combs_l+actual.combs_r,ref.combs_l+ref.combs_r):
                self.assertEqual(a.pos,b.pos)
                np.testing.assert_allclose(a.buffer,b.buffer,atol=2e-6)
                self.assertAlmostEqual(a.filter_state,b.filter_state,places=6)

    def test_complete_stereo_delay_continuity(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse(Path("delay.py").read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="StereoDelayEffect")
        ns = dict(np=np, stereo_delay_into=native_mixer.stereo_delay_into)
        exec(compile(ast.Module(body=[cls],type_ignores=[]),"delay.py","exec"),ns)
        lib = native_mixer._lib
        for sr in (44100,48000):
            ref, actual = [ns[cls.name](sr) for _ in range(2)]
            for effect in (ref,actual):
                effect.enabled = True
                effect.delay_left_ms, effect.delay_right_ms = 10,17
            rng = np.random.default_rng(42)
            for i,n in enumerate([17,480,2048,8192]+[4096]*20):
                block = rng.uniform(-.5,.5,(n,2)).astype(np.float32) if i<4 else np.zeros((n,2),np.float32)
                with patch.object(native_mixer,"_lib",None):
                    expected = ref.process(block)
                with patch.object(native_mixer,"_lib",None if i==5 else lib):
                    out = actual.process(block)
                np.testing.assert_allclose(out,expected,atol=2e-7,rtol=1e-6)
                self.assertEqual(actual.pos,ref.pos)
            np.testing.assert_allclose(actual.buf_l,ref.buf_l,atol=2e-7)
            np.testing.assert_allclose(actual.buf_r,ref.buf_r,atol=2e-7)
            actual.reset()
            self.assertEqual(actual.pos,0)
            self.assertFalse(np.any(actual.buf_l))
            self.assertFalse(np.any(actual.buf_r))

    def test_complete_noise_gate_state(self):
        import ast
        from pathlib import Path
        from unittest.mock import patch
        tree = ast.parse(Path("gate.py").read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n,(ast.ClassDef,ast.FunctionDef))
                 and n.name in ("NoiseGateEffect","_ensure_stereo_float32")]
        ns = dict(np=np, gate_rms=native_mixer.gate_rms,
                  gate_envelope=native_mixer.gate_envelope, scale_audio=native_mixer.scale_audio,
                  process_noise_gate=native_mixer.process_noise_gate)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"gate.py","exec"),ns)
        lib = native_mixer._lib
        for sr in (44100,48000):
            ref, actual = [ns["NoiseGateEffect"](sr) for _ in range(2)]
            for effect in (ref,actual):
                effect.reduction_db = -30
            for i,level in enumerate([0,.2,.2]+[.0001]*40+[.2]*4):
                block = np.full((480 if i%2 else 257,2),level,dtype=np.float32)
                with patch.object(native_mixer,"_lib",None):
                    expected = ref.process(block)
                with patch.object(native_mixer,"_lib",lib):
                    out = actual.process(block)
                np.testing.assert_allclose(out,expected,atol=2e-7)
                self.assertEqual(actual._hold_samples,ref._hold_samples)
                self.assertAlmostEqual(actual._gate_gain,ref._gate_gain,places=12)
            actual.enabled = False
            self.assertIs(actual.process(block),block)
            actual.reset()
            self.assertEqual(actual._gate_gain,0)
            self.assertEqual(actual._hold_samples,0)

    def test_input_stereo_gain_layouts(self):
        rng = np.random.default_rng(42)
        for shape in ((257,), (257,1), (257,2), (257,4), (0,2)):
            data = rng.uniform(-1,1,shape).astype(np.float32)
            original = data.copy()
            stereo = data.reshape(-1,1) if data.ndim == 1 else data
            stereo = np.repeat(stereo,2,axis=1) if stereo.shape[1]==1 else stereo[:,:2]
            for gain in (0., .125, 1., 2., 10.):
                out = native_mixer.input_stereo_gain(data,gain)
                self.assertIsNotNone(out)
                np.testing.assert_array_equal(out,stereo*np.float32(gain))
                np.testing.assert_array_equal(data,original)
        data = np.ones((32,2),dtype=np.float32)
        self.assertIsNone(native_mixer.input_stereo_gain(data[::2],2))
        data64 = data.astype(np.float64)
        if native_mixer._lib is not None and hasattr(native_mixer._lib, "srb_input_stereo_gain_f64"):
            out64 = native_mixer.input_stereo_gain(data64,2)
            self.assertIsNotNone(out64)
            self.assertEqual(out64.dtype, np.float64)
            np.testing.assert_array_equal(out64,data64*2)
            np.testing.assert_array_equal(data64,np.ones((32,2)))
        else:
            self.assertIsNone(native_mixer.input_stereo_gain(data64,2))

    def test_stereo_to_mono_output(self):
        rng = np.random.default_rng(42)
        for n in (0,1,17,480,4096):
            data = rng.uniform(-2,2,(n,2)).astype(np.float32)
            original = data.copy()
            expected = (data[:,0]+data[:,1])*np.float32(.5)
            for shape in ((n,), (n,1)):
                out = np.empty(shape,dtype=np.float32)
                self.assertTrue(native_mixer.stereo_to_mono_into(out,data))
                np.testing.assert_array_equal(out.reshape(-1),expected)
                np.testing.assert_array_equal(data,original)
        data = np.ones((32,2),dtype=np.float32)
        self.assertFalse(native_mixer.stereo_to_mono_into(data[:,0],data))
        self.assertFalse(native_mixer.stereo_to_mono_into(np.empty(16,np.float32),data))
        self.assertFalse(native_mixer.stereo_to_mono_into(np.empty(32,np.float64),data))

    def test_native_capture_queue_boundaries(self):
        for channels in (1,2):
            q = native_mixer.NativeCaptureQueue(channels,8)
            blocks = [np.full((i+1,channels),i,dtype=np.float32) for i in range(12)]
            for block in blocks:
                q.append(block)
            self.assertEqual(len(q),8)
            np.testing.assert_array_equal(q.popleft(),blocks[4])
            out = np.empty((3,channels),dtype=np.float32)
            self.assertEqual(q.read_into(out),3)
            np.testing.assert_array_equal(out,blocks[5][:3])
            np.testing.assert_array_equal(q.popleft(),blocks[5][3:])
            expected = np.concatenate(blocks[6:])
            out = np.full((len(expected)+5,channels),-1,dtype=np.float32)
            self.assertEqual(q.read_into(out),len(expected))
            np.testing.assert_array_equal(out[:len(expected)],expected)
            np.testing.assert_array_equal(out[len(expected):],-1)
            self.assertEqual(len(q),0)
            q.append(blocks[0])
            q.clear()
            self.assertEqual(len(q),0)

    def test_capture_queue_randomized_reference(self):
        from collections import deque
        rng = np.random.default_rng(2026)
        for channels in (1,2):
            q = native_mixer.NativeCaptureQueue(channels,8)
            ref = deque(maxlen=8)
            for i in range(500):
                if rng.random() < .65:
                    block = rng.standard_normal((int(rng.integers(1,1025)),channels)).astype(np.float32)
                    q.append(block)
                    ref.append(block.copy())
                    block.fill(0)
                else:
                    n = int(rng.integers(1,2049))
                    out = np.full((n,channels),-123,dtype=np.float32)
                    expected = out.copy()
                    pos = 0
                    while ref and pos<n:
                        head = ref.popleft()
                        take = min(len(head),n-pos)
                        expected[pos:pos+take] = head[:take]
                        pos += take
                        if take<len(head):
                            ref.appendleft(head[take:])
                    self.assertEqual(q.read_into(out),pos)
                    np.testing.assert_array_equal(out,expected)
                self.assertEqual(len(q),len(ref))
            while ref:
                np.testing.assert_array_equal(q.popleft(),ref.popleft())
            self.assertEqual(len(q),0)

    def test_loudest_stereo_channel(self):
        for left, right, expected in ((.5,.1,0),(.1,.5,1),(.5,.5,0),(0,0,0)):
            block = np.tile(np.array([left,right],dtype=np.float32),(480,1))
            self.assertEqual(native_mixer.loudest_channel(block),expected)
            self.assertEqual(native_mixer.loudest_channel(block[::2]),expected)

    def test_dtmf_key_index_native_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for i in range(500):
            p = rng.random(8)
            if i % 2:
                p[i%4] += 10
                p[4+(i//4)%4] += 10
            with patch.object(native_mixer, "_lib", None):
                expected = native_mixer.dtmf_key_index(p, .1, .01, 20.)
            self.assertEqual(native_mixer.dtmf_key_index(p, .1, .01, 20.), expected)

    def test_mf_pair_valid_native_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for p, total, floor in [(np.array([8., 20.]),100.,1.), (np.array([13.,12.]),100.,1.), (np.array([20.,20.]),100.,100.)] + [(rng.random(2)*100,100.,1.) for _ in range(500)]:
            with patch.object(native_mixer, "_lib", None):
                expected = native_mixer.mf_pair_valid(p,total,floor)
            self.assertEqual(native_mixer.mf_pair_valid(p,total,floor),expected)

    def test_low_mf_key_index_native_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for n in range(1,17):
            for _ in range(32):
                p = rng.random(n)*100
                for energy, total in ((.1,100.),(.001,100.),(.1,0.)):
                    with patch.object(native_mixer, "_lib", None):
                        expected = native_mixer.low_mf_key_index(p,energy,.01,total)
                    self.assertEqual(native_mixer.low_mf_key_index(p,energy,.01,total),expected)
        self.assertEqual(native_mixer.low_mf_key_index(np.array([20.,20.]),.1,.01,100.),0)

    def test_dtmf_debounce_native_parity(self):
        import ctypes
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for required in (1,2,5):
            for gap in (1,5,20):
                a = (ctypes.c_int*4)(-1,0,-1,0)
                b = (ctypes.c_int*4)(-1,0,-1,0)
                for key in rng.integers(-1,4,1000):
                    with patch.object(native_mixer,"_lib",None):
                        expected = native_mixer.dtmf_debounce(a,int(key),required,gap)
                    self.assertEqual(native_mixer.dtmf_debounce(b,int(key),required,gap),expected)
                    self.assertEqual(list(a),list(b))

    def test_low_mf_step_native_parity(self):
        import ctypes
        from unittest.mock import patch
        freqs = (ctypes.c_double*3)(10,20,10)
        a = (ctypes.c_double*5)(0,0,0,0,-1)
        b = (ctypes.c_double*5)(0,0,0,0,-1)
        keys = [10]*5+[-1]*3+[20]*5+[-1]*3+[10]*5+[-1]*50
        for key in keys*100:
            with patch.object(native_mixer,"_lib",None):
                expected = native_mixer.low_mf_step(a,key,freqs,.1,1.,2.,.3)
            self.assertEqual(native_mixer.low_mf_step(b,key,freqs,.1,1.,2.,.3),expected)
            np.testing.assert_allclose(list(a),list(b))

    def test_dtmf_sequence_against_original(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        keys = "123A456B789C*0#D"
        for code in ("", "1", "121", "111", "12#A", "X"):
            native = native_mixer.DTMFSequence(code)
            fallback = native_mixer.DTMFSequence(code)
            sequence = ""
            for key, flags in zip(rng.integers(0,16,2000),rng.integers(0,4,2000)):
                expected = False
                if flags & 1:
                    sequence = ""
                if flags & 2:
                    sequence = (sequence+keys[key])[-len(code):]
                    if sequence == code:
                        expected = True
                        sequence = ""
                with patch.object(native_mixer,"_lib",None):
                    self.assertEqual(fallback.step(int(key),int(flags)),expected)
                self.assertEqual(native.step(int(key),int(flags)),expected)

    def test_local_dtmf_key_native_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for i in range(1000):
            p = rng.random(8)
            if i%2:
                p[i%4] += 5
                p[4+(i//4)%4] += 5
            with patch.object(native_mixer,"_lib",None):
                expected = native_mixer.local_dtmf_key(p,.1,.01,20.)
            self.assertEqual(native_mixer.local_dtmf_key(p,.1,.01,20.),expected)

    def test_local_dtmf_step_parity(self):
        import ctypes
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for required in (0,1,3):
            a = (ctypes.c_double*4)(-1,0,-1,0)
            b = (ctypes.c_double*4)(-1,0,-1,0)
            for i,key in enumerate(rng.integers(-1,4,2000)):
                with patch.object(native_mixer,"_lib",None):
                    expected = native_mixer.local_dtmf_step(a,int(key),i*.04,.2,required)
                self.assertEqual(native_mixer.local_dtmf_step(b,int(key),i*.04,.2,required),expected)
                self.assertEqual(list(a),list(b))

    def test_dtmf_rule_matcher_original_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        alphabet = "123A456B789C*0#D"
        for codes in (["121","21","1"],["1"*33,"#A","X"],[""],[]):
            a = native_mixer.DTMFRuleMatcher(codes)
            b = native_mixer.DTMFRuleMatcher(codes)
            sequence = ""
            for key,flags in zip(rng.integers(0,16,2000),rng.integers(0,4,2000)):
                expected = -1
                if flags & 1:
                    sequence = ""
                if flags & 2:
                    sequence = (sequence+alphabet[key])[-32:]
                    expected = next((i for i,code in enumerate(codes) if sequence.endswith(code)),-1)
                    if expected >= 0:
                        sequence = ""
                with patch.object(native_mixer,"_lib",None):
                    self.assertEqual(a.step(int(key),int(flags)),expected)
                self.assertEqual(b.step(int(key),int(flags)),expected)

    def test_remote_fade_native_parity(self):
        from unittest.mock import patch
        rng = np.random.default_rng(42)
        for n in (0,1,2,240,256):
            for last in (None,np.array([.5,-.3],dtype=np.float32)):
                a = rng.random((256,2)).astype(np.float32)
                b = a.copy()
                with patch.object(native_mixer,"_lib",None):
                    native_mixer.remote_fade(a,n,last)
                native_mixer.remote_fade(b,n,last)
                np.testing.assert_allclose(a,b,atol=1e-7)

    def test_generate_dtmf_native(self):
        for rate in (8000,44100,48000):
            for duration in (0.,.005,.02,.025,.25,.12345):
                n=int(rate*duration)
                fade=int(.01*rate)
                time=np.linspace(0,duration,n,endpoint=False)
                for f1 in (697,770,852,941):
                    for f2 in (1209,1336,1477,1633):
                        expected=.5*np.sin(2*np.pi*f1*time)+.5*np.sin(2*np.pi*f2*time)
                        if fade and n>2*fade:
                            expected[:fade]*=np.linspace(0,1,fade)
                            expected[-fade:]*=np.linspace(1,0,fade)
                        actual=native_mixer.generate_dtmf_native(n,duration,f1,f2,fade)
                        np.testing.assert_allclose(actual,expected.astype(np.float32),atol=1e-7)

    def test_generate_mf_native(self):
        for rate in (8000,44100,48000):
            for duration in (0.,.001,.12345,1.):
                n=int(rate*duration)
                time=np.arange(n)/rate
                for f1,f2 in ((10,25),(50,100),(700,1700)):
                    expected=(.35*(np.sin(2*np.pi*f1*time)+np.sin(2*np.pi*f2*time))).astype(np.float32)
                    np.testing.assert_allclose(native_mixer.generate_mf_native(n,rate,f1,f2),expected,atol=1e-7)

    def test_remote_tone_float32_buffer(self):
        rng=np.random.default_rng(42)
        buf=native_mixer.ToneSampleBuffer(1280,dtype=np.float32)
        pending=np.empty(0,dtype=np.float32)
        for count in rng.integers(1,2500,500):
            x=rng.random(count).astype(np.float32)
            pending=np.concatenate((pending,x))
            buf.append(x)
            x[:]=0
            while len(pending)>=640:
                np.testing.assert_array_equal(buf.window(640,640),pending[:640])
                pending=pending[640:]
            self.assertEqual(len(buf),len(pending))
            self.assertEqual(buf.data.dtype,np.float32)

    def test_tone_buffer_compaction_parity(self):
        from unittest.mock import patch
        for dtype in (np.float32,np.float64):
            a=native_mixer.ToneSampleBuffer(16,dtype=dtype)
            b=native_mixer.ToneSampleBuffer(16,dtype=dtype)
            for i in range(100):
                x=np.arange(i,i+7,dtype=dtype)
                with patch.object(native_mixer,"_lib",None):
                    a.append(x)
                b.append(x)
                while len(a)>=8:
                    np.testing.assert_array_equal(a.window(8,5),b.window(8,5))
                self.assertEqual(len(a),len(b))
                np.testing.assert_array_equal(a.data[a.start:a.end],b.data[b.start:b.end])

    def test_tone_buffer_append_layouts(self):
        for dtype in (np.float32,np.float64):
            buf=native_mixer.ToneSampleBuffer(2,dtype=dtype)
            x=np.arange(20,dtype=dtype)
            for block in (x,x[::2],x.astype(np.int16),x[:0]):
                buf.append(block)
            np.testing.assert_array_equal(buf.window(len(buf),len(buf)),np.concatenate((x,x[::2],x)))

    def test_opus_headroom_parity(self):
        from unittest.mock import patch
        rng=np.random.default_rng(42)
        for channels in (1,2):
            for amplitude in (0.,.1,1.,2.,100.):
                x=(rng.uniform(-1,1,(960,channels))*amplitude).astype(np.float32)
                x[:3,0]=[np.nan,np.inf,-np.inf]
                original=x.copy()
                with patch.object(native_mixer,"_lib",None):
                    expected=native_mixer.opus_headroom(x)
                actual=native_mixer.opus_headroom(x)
                np.testing.assert_allclose(actual,expected,atol=1e-7)
                np.testing.assert_array_equal(x,original)
                self.assertLessEqual(float(np.max(np.abs(actual))),.9500001)

    def test_remote_frame_buffer_reusable(self):
        import ast
        from pathlib import Path
        tree=ast.parse((Path(__file__).resolve().parents[1]/"remote_controller.py").read_text(encoding="utf-8"))
        node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="RemoteFrameBuffer")
        ns={"np":np,"NativeAudioQueue":native_mixer.NativeAudioQueue,"deque":__import__("collections").deque}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"<remote buffer>","exec"),ns)
        fifo=ns["RemoteFrameBuffer"]()
        x=np.arange(3840,dtype=np.float32).reshape(-1,2)
        fifo.append(x)
        a=fifo.read_reusable(960)
        np.testing.assert_array_equal(a,x[:960])
        b=fifo.read_reusable(960)
        self.assertIs(a,b)
        np.testing.assert_array_equal(b,x[960:])
        self.assertEqual(fifo.frames,0)

    def test_opus_planar_interleave(self):
        rng=np.random.default_rng(42)
        for channels in (1,2):
            for frames in (0,1,120,960,1920):
                x=rng.random((channels,frames)).astype(np.float32)
                for src in (x,x[:,::2],x.astype(np.float64)):
                    actual=native_mixer.interleave_planar(src)
                    np.testing.assert_array_equal(actual,np.ascontiguousarray(src.T,dtype=np.float32))
                    self.assertTrue(actual.flags.c_contiguous)

    def test_scale_envelope(self):
        rng=np.random.default_rng(42)
        for n in (0,1,64,960):
            x=rng.random((n,2)).astype(np.float32)
            g=rng.random((n,1)).astype(np.float32)
            for block,gain in ((x,g),(x[::2],g[::2]),(x.astype(np.float64),g)):
                np.testing.assert_array_equal(native_mixer.scale_envelope(block,gain),block*gain)

    def test_missing_remote_audio_state_parity(self):
        from remote_audio import RemoteAudioRouter
        for duration in (0.,.01,.1,1.,3.7):
            a,b=RemoteAudioRouter(),RemoteAudioRouter()
            for router in (a,b):
                r=router.receivers[0]
                r.enabled=True
                r.silence_enabled=True
                r.silence_seconds=.05
                r.fade_out=duration
                router._fade_gain[0]=1.
            for frames in (64,960,127,480,1024,960,960):
                block=np.zeros((frames,2),dtype=np.float32)
                expected=a.detect_silence(0,block,48000)
                a.apply_fade(0,block,48000,audible=False)
                self.assertEqual(b.advance_missing_audio(0,frames,48000),expected)
                self.assertEqual(a._silence_frames[0],b._silence_frames[0])
                self.assertAlmostEqual(a._fade_gain[0],b._fade_gain[0],places=7)

    def test_sanitize_clip_inplace(self):
        from unittest.mock import patch
        x=np.array([np.nan,np.inf,-np.inf,-2.,2.,-0.,0.,.5,-.5],dtype=np.float32)
        for source in (x,x[::2],x.astype(np.float64)):
            a,b=source.copy(),source.copy()
            with patch.object(native_mixer,"_lib",None):
                native_mixer.sanitize_clip_inplace(a)
            self.assertIs(native_mixer.sanitize_clip_inplace(b),b)
            np.testing.assert_array_equal(a,b)
            np.testing.assert_array_equal(np.signbit(a),np.signbit(b))

    def test_programme_gain(self):
        rng=np.random.default_rng(42)
        for n in (1,64,480,960,1024):
            duck=rng.random((n,1),dtype=np.float32)
            for pad in (0.,.2,1.):
                for previous in (0.,.7,1.):
                    for toks in (0.,.3,1.):
                        expected=pad*duck*previous*toks
                        np.testing.assert_allclose(native_mixer.programme_gain(pad,duck,previous,toks),expected,rtol=1e-6,atol=1e-7)
                        self.assertEqual(native_mixer.programme_gain(pad,.5,previous,toks),pad*.5*previous*toks)

    def test_remote_fade_exports_are_distinct(self):
        from unittest.mock import patch
        self.assertTrue(hasattr(native_mixer._lib, "srb_remote_gain_ramp"))
        self.assertTrue(hasattr(native_mixer._lib, "srb_remote_fade"))
        source = np.ones((64, 2), dtype=np.float32)
        actual, state = native_mixer.remote_gain_ramp(source, 0.0, 0.01)
        with patch.object(native_mixer, "_lib", None):
            expected, expected_state = native_mixer.remote_gain_ramp(source, 0.0, 0.01)
        np.testing.assert_allclose(actual, expected, atol=1e-7)
        self.assertAlmostEqual(state, expected_state, places=6)
        legacy, legacy_state = native_mixer.remote_fade(source, 0.0, 0.01)
        np.testing.assert_array_equal(legacy, actual)
        self.assertEqual(legacy_state, state)
        entering = source.copy()
        native_mixer.remote_fade(entering, len(entering))
        np.testing.assert_allclose(entering[:, 0], np.linspace(0, 1, len(entering)), atol=1e-7)

    def test_capture_large_block_reuses_storage(self):
        for channels in (1, 2):
            queue = native_mixer.NativeCaptureQueue(channels)
            source = np.arange(9000 * channels, dtype=np.float32).reshape(9000, channels)
            queue.append(source)
            np.testing.assert_array_equal(queue.popleft(), source)
            storage = queue._scratch
            queue.append(source[:480])
            np.testing.assert_array_equal(queue.popleft(), source[:480])
            self.assertIs(queue._scratch, storage)
            self.assertEqual(len(queue), 0)

    def test_empty_peak_block(self):
        from unittest.mock import patch
        empty = np.empty((0, 2), dtype=np.float32)
        self.assertEqual(native_mixer.peak_level(empty), 0.0)
        with patch.object(native_mixer, "_lib", None):
            self.assertEqual(native_mixer.peak_level(empty), 0.0)

    def test_playback_buffer_growth_and_zero_fill(self):
        queue = native_mixer.NativeAudioQueue()
        source = np.ones((480, 2), dtype=np.float32)
        queue.append(source)
        np.testing.assert_array_equal(queue.read_reusable(480), source)
        queue.append(source)
        result = queue.read_reusable(481)
        np.testing.assert_array_equal(result[:480], source)
        np.testing.assert_array_equal(result[480:], 0)
        storage = queue._read_buffer
        queue.append(source)
        result = queue.read_reusable(600)
        self.assertIs(queue._read_buffer, storage)
        np.testing.assert_array_equal(result[:480], source)
        np.testing.assert_array_equal(result[480:], 0)
        self.assertEqual(queue.frames, 0)

    def test_mix_overlapping_buffers(self):
        storage = np.arange(66, dtype=np.float32).reshape(33, 2)
        original = storage.copy()
        self.assertFalse(native_mixer.mix_add(storage[1:], storage[:-1], 0.5))
        self.assertFalse(native_mixer.mix_add(storage[:-1], storage[1:], 0.5))
        np.testing.assert_array_equal(storage, original)
        block = storage[:32]
        envelope = storage.reshape(-1)[:32].reshape(32, 1)
        self.assertFalse(native_mixer.mix_add(block, block.copy(), envelope))
        np.testing.assert_array_equal(storage, original)
        self.assertTrue(native_mixer.mix_add(block, block, 0.5))
        np.testing.assert_allclose(block, original[:32] * 1.5)

    def test_resample_equal_frame_count_independent_output(self):
        for frames in (1, 64, 480, 960):
            source = np.random.default_rng(42).standard_normal((frames, 2)).astype(np.float32)
            result = native_mixer.resample_stereo(source, frames)
            np.testing.assert_array_equal(result, source)
            self.assertFalse(np.shares_memory(result, source))
            result.fill(0)
            self.assertTrue(np.any(source))

    def test_pcm_empty_and_incomplete_packets(self):
        from unittest.mock import patch
        for library in (native_mixer._lib, None):
            with patch.object(native_mixer, "_lib", library):
                decoded = native_mixer.decode_pcm16le(b"")
                self.assertEqual(decoded.shape, (0,))
                self.assertEqual(decoded.dtype, np.float32)
                with self.assertRaises(ValueError):
                    native_mixer.decode_pcm16le(b"\x00")
                for channels in (1, 2):
                    decoded = native_mixer.decode_remote_pcm16le(b"", channels)
                    self.assertEqual(decoded.shape, (0, 2))
                    self.assertEqual(decoded.dtype, np.float32)
                    self.assertEqual(native_mixer.encode_remote_pcm16le(decoded, channels), b"")
                    with self.assertRaises(ValueError):
                        native_mixer.decode_remote_pcm16le(bytes(2 * channels - 1), channels)

    def test_tone_buffer_aliasing_and_bounds(self):
        from unittest.mock import patch
        for library in (native_mixer._lib, None):
            with patch.object(native_mixer, "_lib", library):
                for dtype in (np.float32, np.float64):
                    buf = native_mixer.ToneSampleBuffer(8, dtype)
                    buf.append(np.arange(8, dtype=dtype))
                    view = buf.window(4, 4)
                    buf.append(view)
                    np.testing.assert_array_equal(buf.window(8, 0), [4, 5, 6, 7, 0, 1, 2, 3])
                    for n, hop in ((9, 0), (1, 9), (-1, 0), (1, -1)):
                        with self.assertRaises(ValueError):
                            buf.window(n, hop)
                    self.assertEqual(len(buf), 8)
                    buf.append(np.empty(0, dtype=dtype))
                    self.assertEqual(len(buf), 8)
                    buf.append(np.arange(10, dtype=dtype))
                    self.assertEqual(len(buf), 18)
                    np.testing.assert_array_equal(buf.window(18, 18), [4, 5, 6, 7, 0, 1, 2, 3] + list(range(10)))
                    self.assertEqual(len(buf), 0)

    def test_empty_ducking_and_transition_blocks(self):
        from unittest.mock import patch
        empty = np.empty((0, 2), dtype=np.float32)
        self.assertEqual(native_mixer.voice_rms(empty), 0.0)
        with patch.object(native_mixer, "_lib", None):
            self.assertEqual(native_mixer.voice_rms(empty), 0.0)
        for entering in (False, True):
            result = native_mixer.transition_envelope(0, 0., 1., 48000., entering)
            self.assertEqual(result.shape, (0, 1))
            self.assertEqual(result.dtype, np.float32)
        result = native_mixer.duck_envelope(0, 1., .2, 0., 1.)
        self.assertEqual(result.shape, (0, 1))
        self.assertEqual(result.dtype, np.float32)

    def test_programme_gain_layouts_and_empty(self):
        from unittest.mock import patch
        base = np.linspace(0., 1., 32, dtype=np.float32).reshape(-1, 1)
        for duck in (base, base[::2], base.astype(np.float64), base[:0], .5):
            expected = .8 * duck * .7 * .6
            actual = native_mixer.programme_gain(.8, duck, .7, .6)
            np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-7)
            with patch.object(native_mixer, "_lib", None):
                fallback = native_mixer.programme_gain(.8, duck, .7, .6)
            np.testing.assert_allclose(actual, fallback, rtol=1e-6, atol=1e-7)
            self.assertEqual(np.shape(actual), np.shape(expected))

    def test_empty_analysis_buffers(self):
        from unittest.mock import patch
        for library in (native_mixer._lib, None):
            with patch.object(native_mixer, "_lib", library):
                for dtype in (np.float32, np.float64):
                    empty = np.empty(0, dtype=dtype)
                    self.assertEqual(native_mixer.tone_energy(empty), 0.0)
                    self.assertEqual(native_mixer.tone_energy(empty, mean=True), 0.0)
                    prepared, energy = native_mixer.tone_prepare(empty, empty)
                    self.assertEqual(prepared.shape, (0,))
                    self.assertEqual(prepared.dtype, dtype)
                    self.assertEqual(energy, 0.0)
                    self.assertEqual(native_mixer.max_channel_power(empty.reshape(0, 2)), 0.0)

    def test_empty_tone_channel(self):
        for dtype in (np.float32, np.float64):
            self.assertEqual(native_mixer.tone_loudest_channel(np.empty((0, 2), dtype=dtype)), 0)

    def test_empty_stereo_channel(self):
        self.assertEqual(native_mixer.loudest_channel(np.empty((0, 2), dtype=np.float32)), 0)

    def test_empty_opus_headroom(self):
        for dtype in (np.float32, np.float64):
            result = native_mixer.opus_headroom(np.empty((0, 2), dtype=dtype))
            self.assertEqual(result.shape, (0, 2))
            self.assertEqual(result.dtype, np.float32)

    def test_empty_planar_interleave(self):
        for channels in (1, 2):
            result = native_mixer.interleave_planar(np.empty((channels, 0), dtype=np.float32))
            self.assertEqual(result.shape, (0, channels))
            self.assertEqual(result.dtype, np.float32)

    def test_scalar_and_empty_scale_envelope(self):
        block = np.ones((8, 2), dtype=np.float32)
        np.testing.assert_array_equal(native_mixer.scale_envelope(block, .5), block * .5)
        result = native_mixer.scale_envelope(block[:0], np.empty((0, 1), dtype=np.float32))
        self.assertEqual(result.shape, (0, 2))

    def test_empty_sanitize_clip(self):
        block = np.empty((0, 2), dtype=np.float32)
        self.assertIs(native_mixer.sanitize_clip_inplace(block), block)

    def test_native_matrix_mix_44100_1(self):
        t = np.arange(1, dtype=np.float64) / 44100
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 1, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_44100_1(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(1) / 44100) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(1, .003, .015, 44100, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_44100_1(self):
        duration = 1 / 44100
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 1, dtype=np.float32), np.linspace(.3, .9, 1, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(1, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_44100_17(self):
        t = np.arange(17, dtype=np.float64) / 44100
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 17, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_44100_17(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(17) / 44100) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(17, .003, .015, 44100, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_44100_17(self):
        duration = 17 / 44100
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 17, dtype=np.float32), np.linspace(.3, .9, 17, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(17, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_44100_64(self):
        t = np.arange(64, dtype=np.float64) / 44100
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 64, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_44100_64(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(64) / 44100) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(64, .003, .015, 44100, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_44100_64(self):
        duration = 64 / 44100
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 64, dtype=np.float32), np.linspace(.3, .9, 64, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(64, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_44100_256(self):
        t = np.arange(256, dtype=np.float64) / 44100
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 256, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_44100_256(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(256) / 44100) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(256, .003, .015, 44100, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_44100_256(self):
        duration = 256 / 44100
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 256, dtype=np.float32), np.linspace(.3, .9, 256, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(256, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_44100_1024(self):
        t = np.arange(1024, dtype=np.float64) / 44100
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 1024, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_44100_1024(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(1024) / 44100) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(1024, .003, .015, 44100, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_44100_1024(self):
        duration = 1024 / 44100
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 1024, dtype=np.float32), np.linspace(.3, .9, 1024, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(1024, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_48000_1(self):
        t = np.arange(1, dtype=np.float64) / 48000
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 1, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_48000_1(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(1) / 48000) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(1, .003, .015, 48000, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_48000_1(self):
        duration = 1 / 48000
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 1, dtype=np.float32), np.linspace(.3, .9, 1, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(1, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_48000_17(self):
        t = np.arange(17, dtype=np.float64) / 48000
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 17, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_48000_17(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(17) / 48000) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(17, .003, .015, 48000, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_48000_17(self):
        duration = 17 / 48000
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 17, dtype=np.float32), np.linspace(.3, .9, 17, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(17, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_48000_64(self):
        t = np.arange(64, dtype=np.float64) / 48000
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 64, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_48000_64(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(64) / 48000) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(64, .003, .015, 48000, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_48000_64(self):
        duration = 64 / 48000
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 64, dtype=np.float32), np.linspace(.3, .9, 64, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(64, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_48000_256(self):
        t = np.arange(256, dtype=np.float64) / 48000
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 256, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_48000_256(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(256) / 48000) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(256, .003, .015, 48000, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_48000_256(self):
        duration = 256 / 48000
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 256, dtype=np.float32), np.linspace(.3, .9, 256, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(256, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_mix_48000_1024(self):
        t = np.arange(1024, dtype=np.float64) / 48000
        src = np.column_stack((np.sin(2*np.pi*697*t), np.sin(2*np.pi*1209*t))).astype(np.float32)
        gain = np.linspace(.1, .9, 1024, dtype=np.float32)[:, None]
        dst = np.full_like(src, .125)
        expected = dst + src * gain
        self.assertTrue(native_mixer.mix_add(dst, src, gain))
        np.testing.assert_allclose(dst, expected, rtol=1e-6, atol=2e-7)

    def test_native_matrix_transition_48000_1024(self):
        for entering in (True, False):
            p = np.clip((.003 + np.arange(1024) / 48000) / .015, 0, 1)
            expected = (p if entering else 1-p).astype(np.float32)[:, None]
            actual = native_mixer.transition_envelope(1024, .003, .015, 48000, entering)
            np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_matrix_duck_48000_1024(self):
        duration = 1024 / 48000
        end = max(.2, 1. - duration * 20)
        expected = np.minimum(np.linspace(1., end, 1024, dtype=np.float32), np.linspace(.3, .9, 1024, dtype=np.float32))[:, None]
        actual = native_mixer.duck_envelope(1024, 1., end, .3, .9)
        np.testing.assert_allclose(actual, expected, atol=2e-7)

    def test_native_audio_extended_matrix(self):
        # 100 independently identified regression scenarios.
        for frames in (1, 17, 64, 256, 1024):
            for layout in ("contiguous", "strided", "reversed", "float64"):
                rng = np.random.default_rng(frames)
                block = rng.uniform(-.9, .9, (frames * 2, 2)).astype(np.float32)
                if layout == "contiguous":
                    block = block[:frames].copy()
                elif layout == "strided":
                    block = block[::2]
                elif layout == "reversed":
                    block = block[:frames][::-1]
                else:
                    block = block[:frames].astype(np.float64)
                for operation in ("voice_rms", "channel_power", "headroom", "envelope", "programme_gain"):
                    with self.subTest(frames=frames, layout=layout, operation=operation):
                        reference = block.astype(np.float64)
                        if operation == "voice_rms":
                            actual = native_mixer.voice_rms(block)
                            expected = np.sqrt(np.max(np.mean(reference**2, axis=0)))
                        elif operation == "channel_power":
                            actual = native_mixer.max_channel_power(block)
                            expected = np.max(np.mean(reference**2, axis=0))
                        elif operation == "headroom":
                            actual = native_mixer.opus_headroom(block)
                            expected = reference * .794328
                            peak = np.max(np.abs(expected))
                            if peak > .95:
                                expected *= .95 / peak
                            self.assertEqual(actual.dtype, np.float32)
                        elif operation == "envelope":
                            gain = np.linspace(.1, .9, frames, dtype=np.float32)[:, None]
                            actual = native_mixer.scale_envelope(block, gain)
                            expected = block * gain
                        else:
                            gain = np.linspace(.1, .9, frames, dtype=block.dtype)[:, None]
                            if layout == "strided":
                                backing = np.empty((frames * 2, 1), dtype=block.dtype)
                                backing[::2] = gain
                                gain = backing[::2]
                            elif layout == "reversed":
                                gain = gain[::-1]
                            actual = native_mixer.programme_gain(.8, gain, .7, .6)
                            expected = .8 * gain * .7 * .6
                        np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=2e-7)

    def test_gain_pcm_and_channel_edge_matrix(self):
        for frames in (0, 1, 17, 64, 128, 256, 480, 512, 960, 1024):
            for gain in (0., .1, .5, 1., 2.):
                for layout in ("contiguous", "reversed", "strided", "float64"):
                    block = np.linspace(-1.5, 1.5, frames * 4, dtype=np.float32).reshape(-1, 2)
                    block = block[::2] if layout == "strided" else block[:frames].copy()
                    if layout == "reversed":
                        block = block[::-1]
                    elif layout == "float64":
                        block = block.astype(np.float64)
                    for operation in ("scale", "clip", "envelope", "power", "voice"):
                        with self.subTest(frames=frames, gain=gain, layout=layout, operation=operation):
                            src = block * gain
                            if operation == "scale":
                                actual = native_mixer.scale_audio(block, gain)
                                expected = src
                            elif operation == "clip":
                                actual = native_mixer.clip_audio(src)
                                expected = np.clip(src, -1, 1)
                            elif operation == "envelope":
                                envelope = np.full((frames, 1), gain, dtype=np.float32)
                                actual = native_mixer.scale_audio(block, envelope)
                                expected = block * envelope
                            elif operation == "power":
                                actual = native_mixer.max_channel_power(src)
                                expected = np.max(np.mean(src.astype(np.float64)**2, axis=0)) if frames else 0.
                            else:
                                actual = native_mixer.voice_rms(src)
                                expected = np.sqrt(np.max(np.mean(src.astype(np.float64)**2, axis=0))) if frames else 0.
                            np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=2e-7)

    def test_unsupported_layout(self):
        dst = np.zeros((32, 2), dtype=np.float32)
        src = np.zeros((32, 4), dtype=np.float32)[:, ::2]
        self.assertFalse(native_mixer.mix_add(dst, src, 1.))
        self.assertFalse(native_mixer.mix_add(dst, src.astype(np.float64), 1.))
        np.testing.assert_array_equal(dst, 0)

if __name__ == "__main__":
    unittest.main()
