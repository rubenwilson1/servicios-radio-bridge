import numpy as np

# -------------------------------------------------------------
# Delay Estéreo Independiente (L / R)
# -------------------------------------------------------------
class StereoDelayEffect:
    def __init__(self, sample_rate=44100, max_delay_ms=1200):
        self.sample_rate = sample_rate
        self.enabled = False
        self.delay_left_ms = 180.0
        self.delay_right_ms = 320.0
        self.feedback = 0.35
        self.mix = 0.30

        self.max_samples = int((max_delay_ms / 1000.0) * sample_rate) + 2048
        self.buf_l = np.zeros(self.max_samples, dtype=np.float32)
        self.buf_r = np.zeros(self.max_samples, dtype=np.float32)
        self.pos = 0

    def process(self, data):
        if not self.enabled or data is None or len(data) == 0:
            return data

        n_samples = len(data)
        d_l = max(1, min(self.max_samples - 1, int((self.delay_left_ms / 1000.0) * self.sample_rate)))
        d_r = max(1, min(self.max_samples - 1, int((self.delay_right_ms / 1000.0) * self.sample_rate)))

        out = np.zeros_like(data)
        for i in range(n_samples):
            w = (self.pos + i) % self.max_samples
            r_l = (w - d_l) % self.max_samples
            r_r = (w - d_r) % self.max_samples

            del_l = self.buf_l[r_l]
            del_r = self.buf_r[r_r]

            in_l = data[i, 0]
            in_r = data[i, 1] if data.shape[1] > 1 else in_l

            self.buf_l[w] = in_l + (del_l * self.feedback)
            self.buf_r[w] = in_r + (del_r * self.feedback)

            out[i, 0] = (in_l * (1.0 - self.mix)) + (del_l * self.mix)
            out[i, 1] = (in_r * (1.0 - self.mix)) + (del_r * self.mix)

        self.pos = (self.pos + n_samples) % self.max_samples
        return out

# -------------------------------------------------------------
# Reverb de Estudio Profesional con Pre-delay (Modelo Dattorro / Lexicon)
# -------------------------------------------------------------
class StereoReverbEffect:
    def __init__(self, sample_rate=44100):
        self.sample_rate = sample_rate
        self.enabled = False
        self.predelay_ms = 25.0       # Retardo inicial para claridad de voz
        self.decay_time = 2.5         # Segundos de cola profunda
        self.damping = 0.40           # Absorción de agudos
        self.low_cut_hz = 120.0       # Limpieza de graves
        self.width = 0.85             # Amplitud estéreo
        self.mix = 0.25               # Dry / Wet

        # Búfer de Pre-delay
        self.max_predelay = int(0.200 * sample_rate) + 128
        self.predelay_buf_l = np.zeros(self.max_predelay, dtype=np.float32)
        self.predelay_buf_r = np.zeros(self.max_predelay, dtype=np.float32)
        self.predelay_pos = 0

        # Tiempos de retardo primos para el tanque difusor (sin acoples metálicos)
        taps_l = [1051, 1361, 1699, 2141]
        taps_r = [1153, 1459, 1787, 2267]
        self.delays_l = [int(t * sample_rate / 44100) for t in taps_l]
        self.delays_r = [int(t * sample_rate / 44100) for t in taps_r]

        self.buffers_l = [np.zeros(d + 128, dtype=np.float32) for d in self.delays_l]
        self.buffers_r = [np.zeros(d + 128, dtype=np.float32) for d in self.delays_r]
        self.pos_l = [0] * len(self.delays_l)
        self.pos_r = [0] * len(self.delays_r)

        self.filter_l = [0.0] * len(self.delays_l)
        self.filter_r = [0.0] * len(self.delays_r)
        self.hp_state = 0.0

    def process(self, data):
        if not self.enabled or data is None or len(data) == 0:
            return data

        n_samples = len(data)
        out = np.zeros_like(data)
        
        # Coeficiente de realimentación acotado matemáticamente (máximo 0.82)
        fb = np.clip(0.35 + (self.decay_time / 10.0) * 0.45, 0.2, 0.82)
        damp = np.clip(self.damping * 0.5, 0.05, 0.65)
        damp_inv = 1.0 - damp

        # Muestras de predelay
        p_samples = max(1, min(self.max_predelay - 1, int((self.predelay_ms / 1000.0) * self.sample_rate)))
        
        # Filtro de corte de graves (Low-cut)
        dt = 1.0 / self.sample_rate
        rc_hp = 1.0 / (2.0 * np.pi * max(20.0, self.low_cut_hz))
        alpha_hp = rc_hp / (rc_hp + dt)

        for i in range(n_samples):
            in_l = data[i, 0]
            in_r = data[i, 1] if data.shape[1] > 1 else in_l

            # 1. Aplicar Pre-delay
            pw = (self.predelay_pos + i) % self.max_predelay
            pr = (pw - p_samples) % self.max_predelay
            self.predelay_buf_l[pw] = in_l
            self.predelay_buf_r[pw] = in_r
            delayed_in = (self.predelay_buf_l[pr] + self.predelay_buf_r[pr]) * 0.5

            # 2. Filtro paso alto para limpiar graves del micrófono
            hp_in = delayed_in - self.hp_state
            self.hp_state = delayed_in - (hp_in * alpha_hp)

            rev_l = 0.0
            rev_r = 0.0

            # 3. Tanque de difusión y reverberación estéreo
            for c in range(len(self.delays_l)):
                buf_l = self.buffers_l[c]
                idx_l = self.pos_l[c]
                tap_out_l = buf_l[idx_l]
                self.filter_l[c] = (tap_out_l * damp_inv) + (self.filter_l[c] * damp)
                buf_l[idx_l] = hp_in + (self.filter_l[c] * fb)
                self.pos_l[c] = (idx_l + 1) % len(buf_l)
                rev_l += tap_out_l

            for c in range(len(self.delays_r)):
                buf_r = self.buffers_r[c]
                idx_r = self.pos_r[c]
                tap_out_r = buf_r[idx_r]
                self.filter_r[c] = (tap_out_r * damp_inv) + (self.filter_r[c] * damp)
                buf_r[idx_r] = hp_in + (self.filter_r[c] * fb)
                self.pos_r[c] = (idx_r + 1) % len(buf_r)
                rev_r += tap_out_r

            rev_l *= 0.25
            rev_r *= 0.25

            # 4. Imagen estéreo espacial y mezcla
            w1 = (1.0 + self.width) * 0.5
            w2 = (1.0 - self.width) * 0.5
            wet_l = (rev_l * w1) + (rev_r * w2)
            wet_r = (rev_r * w1) + (rev_l * w2)

            out[i, 0] = (in_l * (1.0 - self.mix)) + (wet_l * self.mix)
            out[i, 1] = (in_r * (1.0 - self.mix)) + (wet_r * self.mix)

        self.predelay_pos = (self.predelay_pos + n_samples) % self.max_predelay
        return out

class ChannelDSPProcessor:
    def __init__(self, sample_rate=44100):
        self.sample_rate = sample_rate
        self.enabled = True
        
        # Puerta de ruido suave (Sin distorsión)
        self.gate_enabled = True
        self.gate_threshold_db = -40.0
        self._gate_gain = 0.0
        self.attack_ms = 8.0
        self.release_ms = 180.0

        # Efectos estéreo profesionales
        self.stereo_delay = StereoDelayEffect(sample_rate)
        self.stereo_reverb = StereoReverbEffect(sample_rate)

    def process(self, audio_data):
        if not self.enabled or audio_data is None or len(audio_data) == 0:
            return audio_data
        
        data = np.ascontiguousarray(audio_data, dtype=np.float32)
        if data.ndim == 1:
            data = np.column_stack((data, data))
        
        # 1. Puerta de ruido
        if self.gate_enabled and data.size > 0:
            rms = np.sqrt(np.mean(data**2) + 1e-12)
            rms_db = 20.0 * np.log10(rms + 1e-12)
            target_gain = 1.0 if rms_db > self.gate_threshold_db else 0.0
            
            block_len = len(data)
            dt = block_len / float(self.sample_rate)
            tau = (self.attack_ms if target_gain > self._gate_gain else self.release_ms) / 1000.0
            alpha = 1.0 - np.exp(-dt / max(tau, 0.001))
            
            g_start = self._gate_gain
            self._gate_gain += (target_gain - self._gate_gain) * alpha
            g_end = self._gate_gain
            
            envelope = np.linspace(g_start, g_end, block_len, dtype=np.float32)[:, np.newaxis]
            data = data * envelope
        
        # 2. Delay Estéreo
        if self.stereo_delay.enabled:
            data = self.stereo_delay.process(data)
        
        # 3. Reverb Estéreo de Estudio
        if self.stereo_reverb.enabled:
            data = self.stereo_reverb.process(data)

        return np.ascontiguousarray(data, dtype=np.float32)

class CustomDSPProcessor:
    def __init__(self, sample_rate=44100):
        self.sample_rate = sample_rate
        self.enabled = False  # Desactivado por defecto
        
        self.master_processor = ChannelDSPProcessor(sample_rate)
        self.mic_processors = {i: ChannelDSPProcessor(sample_rate) for i in range(1, 4)}
        self.line_processors = {i: ChannelDSPProcessor(sample_rate) for i in range(1, 4)}

        # Compresor y AGC
        self.master_compressor_enabled = False
        self.master_agc_enabled = False
        self.master_comp_ratio = 4.0
        self.master_agc_target_db = -12.0
        self._smooth_rms = 0.05

        # Ecualizador Master (Graves, Medios, Agudos)
        self.eq_enabled = True
        self.eq_low_gain_db = 0.0
        self.eq_mid_gain_db = 0.0
        self.eq_high_gain_db = 0.0
        self.output_gain_pct = 100.0

        self._lp_state = None
        self._hp_state = None

    def process_master(self, audio_data):
        if not self.enabled or audio_data is None or len(audio_data) == 0:
            return audio_data
            
        data = np.ascontiguousarray(audio_data, dtype=np.float32).copy()
        
        # 1. Ecualizador de 3 Bandas
        if self.eq_enabled and data.size > 0:
            dt = 1.0 / self.sample_rate
            rc_low = 1.0 / (2.0 * np.pi * 200.0)
            rc_high = 1.0 / (2.0 * np.pi * 3500.0)
            alpha_low = dt / (rc_low + dt)
            alpha_high = dt / (rc_high + dt)

            low_band = np.zeros_like(data)
            if self._lp_state is None or self._lp_state.shape != data[0].shape:
                self._lp_state = np.zeros_like(data[0])
            for i in range(len(data)):
                self._lp_state += alpha_low * (data[i] - self._lp_state)
                low_band[i] = self._lp_state

            high_band = np.zeros_like(data)
            if self._hp_state is None or self._hp_state.shape != data[0].shape:
                self._hp_state = np.zeros_like(data[0])
            for i in range(len(data)):
                self._hp_state += alpha_high * (data[i] - self._hp_state)
                high_band[i] = data[i] - self._hp_state

            mid_band = data - low_band - high_band

            g_low = np.float32(10.0 ** (self.eq_low_gain_db / 20.0))
            g_mid = np.float32(10.0 ** (self.eq_mid_gain_db / 20.0))
            g_high = np.float32(10.0 ** (self.eq_high_gain_db / 20.0))

            data = (low_band * g_low) + (mid_band * g_mid) + (high_band * g_high)

        # 2. Compresor dinámico maestro
        if self.master_compressor_enabled and data.size > 0:
            peak = float(np.max(np.abs(data)))
            threshold = 0.70
            if peak > threshold:
                excess = peak - threshold
                ratio = max(1.0, float(self.master_comp_ratio))
                compressed_peak = threshold + (excess / ratio)
                gain = np.float32(compressed_peak / peak)
                data = data * gain
                
        # 3. AGC
        if self.master_agc_enabled and data.size > 0:
            current_rms = float(np.sqrt(np.mean(data**2) + 1e-12))
            self._smooth_rms += (current_rms - self._smooth_rms) * 0.05
            if self._smooth_rms > 0.005:
                target_linear = float(10.0 ** (self.master_agc_target_db / 20.0))
                gain = np.float32(np.clip(target_linear / self._smooth_rms, 0.4, 2.5))
                data = data * gain

        # 4. Volumen de Salida Master
        out_gain = np.float32(self.output_gain_pct / 100.0)
        data = data * out_gain

        return np.ascontiguousarray(np.clip(data, -1.0, 1.0), dtype=np.float32)