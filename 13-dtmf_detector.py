import ctypes
import numpy as np
from native_mixer import TonePowerBank, tone_loudest_channel, tone_energy, tone_prepare, ToneSampleBuffer, dtmf_key_index, dtmf_debounce, DTMFSequence

class DTMFDetector:
    """Streaming detector with 40 ms windows and two-window debounce."""
    keys = ("123A", "456B", "789C", "*0#D")
    def __init__(self, target_code="*", sample_rate=44100, duration_ms=40, gap_ms=3000, threshold=-60):
        self.target_code = target_code.strip().upper()
        self.sample_rate = sample_rate
        self.n = int(sample_rate * .04)
        self.hop = self.n // 2
        t = np.arange(self.n) / sample_rate
        self.window = np.hanning(self.n)
        self.bank = np.exp(-2j*np.pi*np.array([697,770,852,941,1209,1336,1477,1633])[:,None]*t)
        self._tone_power = TonePowerBank(self.bank)
        self.required = max(1, int(np.ceil((duration_ms / 1000 - self.n / sample_rate) / (self.hop / sample_rate))) + 1)
        self.max_gap = max(1, int(gap_ms / 1000 * sample_rate / self.hop))
        self.threshold = 10 ** (threshold / 10)
        self.reset()
    def reset(self):
        self.buffer = ToneSampleBuffer(self.n * 2)
        self._debounce = (ctypes.c_int*4)(-1,0,-1,0)
        self._sequence = DTMFSequence(self.target_code)
    def process_chunk(self, chunk):
        a = np.asarray(chunk, dtype=float)
        if a.ndim == 2:
            a = a[:, tone_loudest_channel(a)]
        self.buffer.append(a)
        matched = False
        while len(self.buffer) >= self.n:
            x = self.buffer.window(self.n, self.hop)
            w, energy = tone_prepare(x, self.window)
            p = self._tone_power.power(w)
            total = tone_energy(w)*self.n
            index = dtmf_key_index(p, energy, self.threshold, total)
            flags = dtmf_debounce(self._debounce, index, self.required, self.max_gap)
            if self._sequence.step(index, flags):
                matched = True
        return matched
