import unittest
from remote_pcm import PCM_FORMATS, OPUS_FORMATS, wire_bitrate, pcm_label, migrate_opus_bitrate
from remote_transport import BITRATES, MAX_PACKET


def test_opus_range_values():
    assert OPUS_FORMATS == tuple(range(6000, 512001, 1000))
    assert all(rate in BITRATES for rate in OPUS_FORMATS)


class PCMFormatsTest(unittest.TestCase):
    def test_opus_range(self):
        self.assertEqual(BITRATES, tuple(range(6000, 512001, 1000)))
        self.assertEqual(migrate_opus_bitrate(129000), 129000)

    def test_all_formats(self):
        self.assertEqual(len(PCM_FORMATS), 18)
        self.assertEqual(set(PCM_FORMATS.values()), {(r,c) for r in (8000,11025,12000,16000,22050,24000,32000,44100,48000) for c in (1,2)})
        self.assertFalse(set(PCM_FORMATS).intersection(OPUS_FORMATS))
        self.assertEqual(PCM_FORMATS[1411200], (44100,2))
        self.assertEqual(PCM_FORMATS[1536000], (48000,2))
        for code, (rate, channels) in PCM_FORMATS.items():
            self.assertNotIn(code, BITRATES)
            self.assertEqual(migrate_opus_bitrate(code), 512000)
            self.assertEqual(wire_bitrate(code), rate*channels*16)
            self.assertLessEqual(((rate+49)//50)*channels*2, MAX_PACKET)
            self.assertIn(str(rate), pcm_label(code))
            phase = total = 0
            for _ in range(50):
                frames, phase = divmod(rate+phase, 50)
                total += frames
            self.assertEqual(total, rate)

if __name__ == "__main__":
    unittest.main()
