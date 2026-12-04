import ctypes
import numpy as np
from native_mixer import TonePowerBank, tone_loudest_channel, tone_energy, tone_prepare, ToneSampleBuffer, mf_pair_valid, low_mf_key_index, low_mf_step, generate_mf_native

def generate_mf(f1, f2, duration=1.0, sample_rate=44100):
    if not 10 <= f1 < sample_rate/2 or not 10 <= f2 < sample_rate/2 or f1 == f2:
        raise ValueError("Frecuencias MF inválidas")
    native = generate_mf_native(int(duration*sample_rate),sample_rate,f1,f2)
    if native is not None:
        return native
    t = np.arange(int(duration*sample_rate))/sample_rate
    return (.35*(np.sin(2*np.pi*f1*t)+np.sin(2*np.pi*f2*t))).astype(np.float32)

class MFDetector:
    def __init__(self, f1, f2, sample_rate=44100):
        generate_mf(f1,f2,.001,sample_rate)
        self.n = int(sample_rate*max(.12, 4/min(f1,f2), 3/abs(f1-f2)))
        self.hop = self.n//2
        t = np.arange(self.n)/sample_rate
        self.window = np.hanning(self.n)
        self.bank = np.exp(-2j*np.pi*np.array([f1,f2])[:,None]*t)
        self._tone_power = TonePowerBank(self.bank)
        self.reset()
    def reset(self):
        self.buffer = ToneSampleBuffer(self.n * 2)
        self.latched = False
    def process_chunk(self, chunk):
        a = np.asarray(chunk,dtype=float)
        if a.ndim == 2:
            a = a[:, tone_loudest_channel(a)]
        self.buffer.append(a)
        matched = False
        while len(self.buffer) >= self.n:
            x = self.buffer.window(self.n, self.hop)
            w, _ = tone_prepare(x, self.window)
            p = self._tone_power.power(w)
            total = tone_energy(w)*self.n
            valid = mf_pair_valid(p, total, self.n**2*1e-7)
            if valid and not self.latched:
                matched = True
            self.latched = valid
        return matched


def parse_low_mf(code):
    values = tuple(float(v.strip().replace(",", ".")) for v in code.split(";"))
    if not 1 <= len(values) <= 16 or any(not 5 <= v <= 100 for v in values):
        raise ValueError("Frecuencias MF: 5 a 100 Hz, separadas por punto y coma")
    return values

class LowMFSequenceDetector:
    def __init__(self, frequencies, duration=2.0, gap=5.0, sample_rate=44100, threshold=-50):
        self.freqs = tuple(frequencies)
        self.sr = sample_rate
        self.n = int(sample_rate * min(duration, max(1.0, 5/min(self.freqs))))
        self.hop = max(1, sample_rate//10)
        self.duration = max(duration, self.n/sample_rate)
        self.gap = gap
        self.threshold = 10**(threshold/10)
        self.window = np.hanning(self.n)
        self.bank = np.exp(-2j*np.pi*np.array(self.freqs)[:,None]*np.arange(self.n)/sample_rate)
        self._tone_power = TonePowerBank(self.bank)
        self.reset()
    def reset(self):
        self.buffer = ToneSampleBuffer(self.n * 2)
        self._sequence_state = (ctypes.c_double*5)(0,0,0,0,-1)
        self._sequence_freqs = (ctypes.c_double*len(self.freqs))(*self.freqs)
    def process_chunk(self, chunk):
        a = np.asarray(chunk,dtype=float)
        if a.ndim == 2:
            a = a[:, tone_loudest_channel(a)]
        self.buffer.append(a)
        matched = False
        dt = self.hop/self.sr
        while len(self.buffer)>=self.n:
            x = self.buffer.window(self.n, self.hop)
            w, energy = tone_prepare(x, self.window)
            total = tone_energy(w)*self.n
            p = self._tone_power.power(w)
            index = low_mf_key_index(p, energy, self.threshold, total)
            key = self.freqs[index] if index >= 0 else None
            if low_mf_step(self._sequence_state, -1. if key is None else key, self._sequence_freqs, dt, self.gap, self.duration, max(dt,self.duration-self.n/self.sr)):
                matched = True
        return matched
