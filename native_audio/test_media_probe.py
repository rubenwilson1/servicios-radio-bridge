"""Pruebas de la sonda de medios (native_audio/media_probe.cpp + media_probe_native.py).

Las pruebas de cabeceras usan archivos sintéticos hechos aquí mismo, sin
dependencias externas. Las pruebas del DLL se saltan si la biblioteca no trae
la sonda; las del camino Python siempre corren.
"""
import ctypes
import os
import struct
import tempfile
import time
import unittest
import wave

import media_probe_native as probe
import native_mixer

_HAS_NATIVE = probe.available()
EXTS = (".mp3", ".wav", ".ogg", ".flac")


def write_wav(path, seconds, rate=8000):
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00\x00\x00" * int(seconds * rate))


def write_mp3_xing(path, frames, id3=0):
    # MPEG1 Layer III, 128 kbps, 44100 Hz, estéreo: frame de 417 bytes.
    frame = bytearray(417)
    frame[0:4] = b"\xff\xfb\x90\x00"
    frame[4 + 32:4 + 32 + 4] = b"Xing"
    frame[4 + 32 + 4:4 + 32 + 8] = struct.pack(">I", 1)
    frame[4 + 32 + 8:4 + 32 + 12] = struct.pack(">I", frames)
    with open(path, "wb") as f:
        if id3:
            size = id3
            syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
            f.write(b"ID3\x03\x00\x00" + syncsafe + b"\x00" * id3)
        f.write(bytes(frame))


def write_mp3_cbr(path):
    frame = bytearray(417)
    frame[0:4] = b"\xff\xfb\x90\x00"
    with open(path, "wb") as f:
        for _ in range(10):
            f.write(bytes(frame))


def write_flac_header(path, rate, total):
    info = bytearray(34)
    info[10] = (rate >> 12) & 0xFF
    info[11] = (rate >> 4) & 0xFF
    info[12] = ((rate & 0x0F) << 4) | (1 << 1)
    info[13] = (total >> 32) & 0x0F
    info[14:18] = struct.pack(">I", total & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"fLaC" + b"\x80\x00\x00\x22" + bytes(info))


def ogg_page(header_type, granule, payload):
    return (b"OggS" + bytes([0, header_type]) + struct.pack("<Q", granule) +
            struct.pack("<III", 1, 0, 0) + bytes([1, len(payload)]) + payload)


def write_ogg_vorbis(path, rate, granule):
    ident = b"\x01vorbis" + struct.pack("<IBIiII", 0, 2, rate, 0, 0, 0) + b"\xb8\x01"
    with open(path, "wb") as f:
        f.write(ogg_page(2, 0, ident))
        f.write(ogg_page(4, granule, b"\x00" * 10))


def write_ogg_opus(path, preskip, granule):
    head = b"OpusHead" + bytes([1, 2]) + struct.pack("<H", preskip) + struct.pack("<IhB", 44100, 0, 0)
    with open(path, "wb") as f:
        f.write(ogg_page(2, 0, head))
        f.write(ogg_page(4, granule, b"\x00" * 10))


@unittest.skipUnless(_HAS_NATIVE, "srb_audio sin sonda de medios")
class NativeHeaderProbeTests(unittest.TestCase):
    def setUp(self):
        probe.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def p(self, name):
        return os.path.join(self.tmp.name, name)

    def test_wav(self):
        write_wav(self.p("a.wav"), 2.5)
        self.assertAlmostEqual(probe.duration(self.p("a.wav")), 2.5, places=3)

    def test_wav_with_unicode_name(self):
        path = self.p("canción ñandú.wav")
        write_wav(path, 1.0)
        self.assertAlmostEqual(probe.duration(path), 1.0, places=3)

    def test_mp3_xing(self):
        write_mp3_xing(self.p("a.mp3"), 1000)
        self.assertAlmostEqual(probe.duration(self.p("a.mp3")), 1000 * 1152 / 44100, places=3)

    def test_mp3_xing_after_id3(self):
        write_mp3_xing(self.p("b.mp3"), 500, id3=300)
        self.assertAlmostEqual(probe.duration(self.p("b.mp3")), 500 * 1152 / 44100, places=3)

    def test_mp3_without_header_falls_back(self):
        write_mp3_cbr(self.p("cbr.mp3"))
        self.assertIsNone(probe.duration(self.p("cbr.mp3")))

    def test_flac(self):
        write_flac_header(self.p("a.flac"), 44100, 441000)
        self.assertAlmostEqual(probe.duration(self.p("a.flac")), 10.0, places=3)

    def test_flac_unknown_total_falls_back(self):
        write_flac_header(self.p("u.flac"), 44100, 0)
        self.assertIsNone(probe.duration(self.p("u.flac")))

    def test_ogg_vorbis(self):
        write_ogg_vorbis(self.p("a.ogg"), 44100, 88200)
        self.assertAlmostEqual(probe.duration(self.p("a.ogg")), 2.0, places=3)

    def test_ogg_opus_discounts_preskip(self):
        write_ogg_opus(self.p("a.opus"), 312, 48312)
        self.assertAlmostEqual(probe.duration(self.p("a.opus")), 1.0, places=3)

    def test_garbage_and_missing(self):
        with open(self.p("x.wav"), "wb") as f:
            f.write(b"no es audio")
        self.assertIsNone(probe.duration(self.p("x.wav")))
        self.assertIsNone(probe.duration(self.p("no_existe.wav")))
        with open(self.p("empty.mp3"), "wb"):
            pass
        self.assertIsNone(probe.duration(self.p("empty.mp3")))

    def test_truncated_wav_uses_real_size(self):
        write_wav(self.p("t.wav"), 2.0)
        with open(self.p("t.wav"), "r+b") as f:
            f.truncate(44 + 8000 * 4)  # solo 1 s de datos reales
        self.assertAlmostEqual(probe.duration(self.p("t.wav")), 1.0, places=3)


class DurationCacheTests(unittest.TestCase):
    def setUp(self):
        probe.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_remember_and_invalidate_on_change(self):
        path = os.path.join(self.tmp.name, "c.wav")
        write_wav(path, 1.0)
        probe.remember(path, 123.0)
        self.assertEqual(probe.duration(path, use_native=False), 123.0)
        time.sleep(0.01)
        write_wav(path, 3.0)  # cambia tamaño: la cache deja de valer
        self.assertIsNone(probe.duration(path, use_native=False))

    def test_never_returns_zero(self):
        probe.remember("", 5.0)
        probe.remember(os.path.join(self.tmp.name, "nada.wav"), 0.0)
        self.assertIsNone(probe.duration(os.path.join(self.tmp.name, "nada.wav")))

    @unittest.skipUnless(_HAS_NATIVE, "srb_audio sin sonda de medios")
    def test_parallel_batch(self):
        paths = []
        for i in range(12):
            path = os.path.join(self.tmp.name, "p%d.wav" % i)
            write_wav(path, 1.0 + i)
            paths.append(path)
        paths.append(os.path.join(self.tmp.name, "falta.wav"))
        result = probe.durations(paths)
        for i in range(12):
            self.assertAlmostEqual(result[paths[i]], 1.0 + i, places=3)
        self.assertIsNone(result[paths[-1]])


class FolderListTests(unittest.TestCase):
    def setUp(self):
        probe.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in ("uno.mp3", "DOS.WAV", "tres.txt", "cuatro.flac", "ñu.ogg"):
            with open(os.path.join(self.tmp.name, name), "wb") as f:
                f.write(b"x")
        os.mkdir(os.path.join(self.tmp.name, "carpeta.mp3"))

    def names(self, files):
        return sorted(os.path.basename(f) for f in files)

    def test_lists_audio_files_only(self):
        files = probe.audio_files(self.tmp.name, EXTS)
        self.assertEqual(self.names(files), ["DOS.WAV", "cuatro.flac", "uno.mp3", "ñu.ogg"])

    def test_cache_refreshes_when_folder_changes(self):
        first = probe.audio_files(self.tmp.name, EXTS)
        self.assertEqual(len(first), 4)
        time.sleep(0.05)
        with open(os.path.join(self.tmp.name, "nuevo.mp3"), "wb") as f:
            f.write(b"x")
        os.utime(self.tmp.name, None)
        self.assertEqual(len(probe.audio_files(self.tmp.name, EXTS)), 5)

    def test_missing_folder_returns_none(self):
        self.assertIsNone(probe.audio_files(os.path.join(self.tmp.name, "nada"), EXTS))

    @unittest.skipUnless(_HAS_NATIVE, "srb_audio sin sonda de medios")
    def test_native_matches_python_fallback(self):
        native = probe.audio_files(self.tmp.name, EXTS)
        probe.clear()
        saved = native_mixer._lib
        try:
            native_mixer._lib = None
            fallback = probe.audio_files(self.tmp.name, EXTS)
        finally:
            native_mixer._lib = saved
        self.assertEqual(self.names(native), self.names(fallback))

    @unittest.skipUnless(_HAS_NATIVE, "srb_audio sin sonda de medios")
    def test_large_folder_buffer_growth(self):
        big = tempfile.TemporaryDirectory()
        self.addCleanup(big.cleanup)
        for i in range(600):
            with open(os.path.join(big.name, "pista_numero_%04d_con_nombre_largo.mp3" % i), "wb") as f:
                f.write(b"x")
        self.assertEqual(len(probe.audio_files(big.name, EXTS)), 600)


if __name__ == "__main__":
    unittest.main()
