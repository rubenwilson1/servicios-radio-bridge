"""Opus packet codec for remote audio; network transport is separate."""
import numpy as np
from fractions import Fraction
from native_mixer import opus_headroom, interleave_planar, NativeRemoteOpusEncoder, NativeRemoteOpusDecoder

RATE = 48000
FRAME = 960

class RemoteOpusEncoder:
    def __init__(self, bitrate=128000, channels=2):
        import av
        if channels not in (1, 2):
            raise ValueError("Canales inválidos")
        self.av = av
        self.channels = channels
        bitrate = max(6000, min(512000, int(bitrate)))
        self.native = NativeRemoteOpusEncoder.open(av, bitrate, channels)
        if self.native is not None:
            return
        self.layout = "stereo" if channels == 2 else "mono"
        self.codec = av.CodecContext.create("libopus", "w")
        self.codec.sample_rate = RATE
        self.codec.layout = self.layout
        self.codec.format = "flt"
        self.codec.bit_rate = bitrate
        self.codec.time_base = Fraction(1, RATE)
        self.codec.options = {"application": "audio", "frame_duration": "20", "compression_level": "10", "vbr": "on"}
        self.codec.open()
        self.pts = 0

    def encode(self, pcm):
        block = np.asarray(pcm, dtype=np.float32)
        if block.shape != (FRAME, self.channels):
            raise ValueError("Se requiere un bloque Opus de 20 ms a 48 kHz")
        if self.native is not None:
            return self.native.encode(block)
        # Reserve headroom for codec reconstruction peaks; avoid hard clipping.
        block = opus_headroom(block)
        frame = self.av.AudioFrame.from_ndarray(
            block.reshape(1, -1), format="flt", layout=self.layout)
        frame.sample_rate = RATE
        frame.time_base = Fraction(1, RATE)
        frame.pts = self.pts
        self.pts += FRAME
        return [bytes(packet) for packet in self.codec.encode(frame)]

class RemoteOpusDecoder:
    def __init__(self, channels=2):
        import av
        if channels not in (1, 2):
            raise ValueError("Canales inválidos")
        self.av = av
        self.channels = channels
        self.native = NativeRemoteOpusDecoder.open(av, channels)
        if self.native is not None:
            return
        self.codec = av.CodecContext.create("opus", "r")
        self.codec.sample_rate = RATE
        self.codec.layout = "stereo" if channels == 2 else "mono"
        self.codec.open()
        self.resampler = av.AudioResampler(format="fltp",
            layout="stereo" if channels == 2 else "mono", rate=RATE)

    def decode(self, packet):
        if not packet or len(packet) > 4000:
            raise ValueError("Paquete Opus inválido")
        if self.native is not None:
            return self.native.decode(packet)
        blocks = []
        for frame in self.codec.decode(self.av.Packet(packet)):
            for converted in self.resampler.resample(frame):
                blocks.append(interleave_planar(converted.to_ndarray()))
        return blocks
