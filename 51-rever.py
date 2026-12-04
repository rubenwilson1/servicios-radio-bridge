import numpy as np
from native_mixer import reverb_allpass_into, reverb_comb_into, reverb_comb_accumulate, reverb_predelay, reverb_mix, process_reverb
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QFormLayout, QSpinBox,
    QDoubleSpinBox, QCheckBox, QDialogButtonBox
)

try:
    from scipy.signal import lfilter as _lfilter
    _HAS_SCIPY = True
except ImportError:
    _HAS_SCIPY = False


class AllPassFilter:
    """Filtro pasa-todo de Schroeder unitario (ganancia plana = 1.0 en todas las frecuencias)."""
    def __init__(self, delay_samples, feedback=0.5):
        self.delay = max(1, int(delay_samples))
        self.buffer = np.zeros(self.delay, dtype=np.float32)
        self.pos = 0
        self.feedback = float(feedback)

    def reset(self):
        self.buffer.fill(0.0)
        self.pos = 0

    def process_block(self, x, out=None):
        n = len(x)
        if out is None:
            out = np.empty(n, dtype=np.float32)
        fb = np.float32(self.feedback)
        delay = self.delay
        buf = self.buffer
        pos = self.pos
        if reverb_allpass_into(out, x, buf, pos, fb):
            self.pos = (pos + n) % delay
            return out
        idx = 0

        while idx < n:
            chunk = min(n - idx, delay)
            end_pos = pos + chunk
            if end_pos <= delay:
                buf_out = buf[pos:end_pos]
                new_buf = x[idx:idx + chunk] + buf_out * fb
                out[idx:idx + chunk] = buf_out - new_buf * fb
                buf[pos:end_pos] = new_buf
            else:
                first = delay - pos
                second = chunk - first
                buf_out = np.concatenate((buf[pos:], buf[:second]))
                new_buf = x[idx:idx + chunk] + buf_out * fb
                out[idx:idx + chunk] = buf_out - new_buf * fb
                buf[pos:] = new_buf[:first]
                buf[:second] = new_buf[first:]
            pos = end_pos % delay
            idx += chunk

        self.pos = pos
        return out


class CombFilter:
    """Filtro Comb con amortiguación de agudos (1-pole lowpass) 100% vectorizado."""
    def __init__(self, delay_samples):
        self.delay = max(1, int(delay_samples))
        self.buffer = np.zeros(self.delay, dtype=np.float32)
        self.pos = 0
        self.filter_state = 0.0
        self._damp_cache = None
        self._coeffs = None
        self._powers = None

    def reset(self):
        self.buffer.fill(0.0)
        self.pos = 0
        self.filter_state = 0.0

    def _lowpass_block(self, buf_out, damp):
        if self._damp_cache != damp:
            self._damp_cache = damp
            if _HAS_SCIPY:
                self._coeffs = (np.array([1.0 - damp], dtype=np.float64),
                                np.array([1.0, -damp], dtype=np.float64))
            else:
                self._powers = damp ** np.arange(64, dtype=np.float64)
        if _HAS_SCIPY:
            b, a = self._coeffs
            zi = np.array([damp * self.filter_state], dtype=np.float64)
            filtered, _ = _lfilter(b, a, buf_out.astype(np.float64), zi=zi)
            fs = float(filtered[-1])
            self.filter_state = 0.0 if abs(fs) < 1e-15 else fs
            return filtered.astype(np.float32)

        # Fallback vectorizado en NumPy sin bucles por muestra (evita chasquidos de CPU)
        n = len(buf_out)
        if n == 0:
            return buf_out
        alpha = 1.0 - damp
        beta = damp
        out = np.empty(n, dtype=np.float32)
        sub_size = 64
        y_prev = float(self.filter_state)
        powers = self._powers

        for start in range(0, n, sub_size):
            end = min(start + sub_size, n)
            m = end - start
            w = powers[:m]
            x_sub = buf_out[start:end].astype(np.float64)
            z = (alpha * x_sub) / w
            y_sub = np.cumsum(z) * w + (beta * w) * y_prev
            out[start:end] = y_sub.astype(np.float32)
            y_prev = float(y_sub[-1])

        self.filter_state = 0.0 if abs(y_prev) < 1e-15 else y_prev
        return out

    def process_block(self, x, feedback, damp):
        n = len(x)
        out = np.empty(n, dtype=np.float32)
        fb = np.float32(feedback)
        delay = self.delay
        buf = self.buffer
        pos = self.pos
        state = reverb_comb_into(out, x, buf, pos, fb, damp, self.filter_state)
        if state is not None:
            self.filter_state = state
            self.pos = (pos + n) % delay
            return out
        idx = 0

        while idx < n:
            chunk = min(n - idx, delay)
            end_pos = pos + chunk
            if end_pos <= delay:
                buf_out = buf[pos:end_pos]
                out[idx:idx + chunk] = buf_out
                filtered = self._lowpass_block(buf_out, damp)
                buf[pos:end_pos] = x[idx:idx + chunk] + filtered * fb
            else:
                first = delay - pos
                second = chunk - first
                buf_out = np.concatenate((buf[pos:], buf[:second]))
                out[idx:idx + chunk] = buf_out
                filtered = self._lowpass_block(buf_out, damp)
                new_buf = x[idx:idx + chunk] + filtered * fb
                buf[pos:] = new_buf[:first]
                buf[:second] = new_buf[first:]
            pos = end_pos % delay
            idx += chunk

        self.pos = pos
        return out

    def accumulate_block(self, acc, x, feedback, damp):
        state = reverb_comb_accumulate(acc, x, self.buffer, self.pos,
                                       feedback, damp, self.filter_state)
        if state is None:
            acc += self.process_block(x, feedback, damp)
        else:
            self.filter_state = state
            self.pos = (self.pos + len(x)) % self.delay


class StereoReverbEffect:
    """Motor de reverberación de ultra-alta densidad y decaimiento masivo (hasta 24s)."""
    def __init__(self, sample_rate=44100):
        self.sample_rate = max(8000, int(sample_rate))
        self.enabled = False
        self._was_enabled = False
        self.predelay_ms = 40.0
        self.decay_time = 20.0
        self.damping = 0.25
        self.width = 0.95
        self.mix = 0.45
        self._filters_ready = False
        self._acc_l = np.empty(0, dtype=np.float32)
        self._acc_r = np.empty(0, dtype=np.float32)
        self._diff_work = [np.empty(0, dtype=np.float32) for _ in range(2)]

    def _build_filters(self, sr):
        self.sample_rate = max(8000, int(sr))
        self.max_predelay = int(0.500 * self.sample_rate) + 4096
        self.predelay_buf = np.zeros(self.max_predelay, dtype=np.float32)
        self.predelay_pos = 0

        sr_factor = self.sample_rate / 44100.0

        allpass_taps = [353, 587, 821, 1117]
        self.input_diffusers = [AllPassFilter(int(t * sr_factor), feedback=0.55) for t in allpass_taps]

        comb_taps_l = [2251, 2411, 2617, 2791, 2969, 3163, 3343, 3527]
        comb_taps_r = [2281, 2437, 2633, 2819, 2999, 3187, 3371, 3559]
        self.combs_l = [CombFilter(int(t * sr_factor)) for t in comb_taps_l]
        self.combs_r = [CombFilter(int(t * sr_factor)) for t in comb_taps_r]

        self.out_ap_l1 = AllPassFilter(int(1259 * sr_factor), feedback=0.5)
        self.out_ap_l2 = AllPassFilter(int(443 * sr_factor), feedback=0.5)
        self.out_ap_r1 = AllPassFilter(int(1289 * sr_factor), feedback=0.5)
        self.out_ap_r2 = AllPassFilter(int(461 * sr_factor), feedback=0.5)
        self._filters_ready = True

    def set_sample_rate(self, sr):
        sr = max(8000, int(sr))
        if sr != self.sample_rate:
            if self._filters_ready:
                self._build_filters(sr)
            else:
                self.sample_rate = sr

    def reset(self):
        if not self._filters_ready:
            return
        self.predelay_buf.fill(0.0)
        self.predelay_pos = 0
        for ap in self.input_diffusers:
            ap.reset()
        for comb in self.combs_l:
            comb.reset()
        for comb in self.combs_r:
            comb.reset()
        self.out_ap_l1.reset()
        self.out_ap_l2.reset()
        self.out_ap_r1.reset()
        self.out_ap_r2.reset()

    def _process_chunk(self, stereo_chunk, fb, damp, comb_norm, p_samples, w1, w2, mix):
        m = len(stereo_chunk)
        if len(self._diff_work[0]) < m:
            self._diff_work = [np.empty(m, dtype=np.float32) for _ in range(2)]
        if len(self._acc_l) < m:
            self._acc_l = np.empty(m, dtype=np.float32)
            self._acc_r = np.empty(m, dtype=np.float32)
        # Mezcla equilibrada para conservar la voz directa y hacer audible la cola.
        dry_gain = np.float32(1.0 - (mix * 0.35))
        wet_gain = np.float32(mix * 1.45)
        native = process_reverb(stereo_chunk, self, p_samples, fb, damp, comb_norm,
                                w1, w2, dry_gain, wet_gain)
        if native is not None:
            return native

        max_p = self.max_predelay
        pw = self.predelay_pos
        diff_in = reverb_predelay(stereo_chunk, self.predelay_buf, pw, p_samples)
        if diff_in is None:
            mono_in = (stereo_chunk[:, 0] + stereo_chunk[:, 1]) * np.float32(0.5)

            max_p = self.max_predelay
            pw = self.predelay_pos
            if pw + m <= max_p:
                self.predelay_buf[pw:pw + m] = mono_in
            else:
                first = max_p - pw
                self.predelay_buf[pw:] = mono_in[:first]
                self.predelay_buf[:m - first] = mono_in[first:]

            pr = (pw - p_samples) % max_p
            if pr + m <= max_p:
                diff_in = self.predelay_buf[pr:pr + m].copy()
            else:
                first_r = max_p - pr
                diff_in = np.concatenate((self.predelay_buf[pr:], self.predelay_buf[:m - first_r]))

        self.predelay_pos = (pw + m) % max_p

        for i, ap in enumerate(self.input_diffusers):
            diff_in = ap.process_block(diff_in, self._diff_work[i % 2][:m])

        acc_l = self._acc_l[:m]
        acc_l.fill(0)
        for comb in self.combs_l:
            comb.accumulate_block(acc_l, diff_in, fb, damp)

        acc_r = self._acc_r[:m]
        acc_r.fill(0)
        for comb in self.combs_r:
            comb.accumulate_block(acc_r, diff_in, fb, damp)

        acc_l *= comb_norm
        acc_r *= comb_norm

        # Input diffusion has finished; its workspaces can now be reused.
        tmp = self._diff_work[0][:m]
        self.out_ap_l1.process_block(acc_l, tmp)
        out_l = self.out_ap_l2.process_block(tmp, acc_l)
        self.out_ap_r1.process_block(acc_r, tmp)
        out_r = self.out_ap_r2.process_block(tmp, acc_r)

        native = reverb_mix(stereo_chunk, out_l, out_r, w1, w2, dry_gain, wet_gain)
        if native is not None:
            return native
        wet_l = (out_l * w1) + (out_r * w2)
        wet_r = (out_r * w1) + (out_l * w2)
        out = np.empty((m, 2), dtype=np.float32)
        out[:, 0] = (stereo_chunk[:, 0] * dry_gain) + (wet_l * wet_gain)
        out[:, 1] = (stereo_chunk[:, 1] * dry_gain) + (wet_r * wet_gain)
        return out

    def process(self, data):
        if data is None or len(data) == 0:
            return data

        if not self.enabled:
            self._was_enabled = False
            return data

        if not self._filters_ready:
            self._build_filters(self.sample_rate)
        if not self._was_enabled:
            self.reset()
            self._was_enabled = True

        orig_ndim = data.ndim
        orig_channels = 1 if orig_ndim == 1 else data.shape[1]

        arr = np.asarray(data, dtype=np.float32)
        if orig_ndim == 1:
            stereo = np.column_stack((arr, arr))
        elif orig_channels == 1:
            stereo = np.column_stack((arr[:, 0], arr[:, 0]))
        else:
            stereo = arr[:, :2]

        decay_time = float(self.decay_time)
        damping = float(self.damping)
        predelay_ms = float(self.predelay_ms)
        width = float(self.width)
        mix = float(np.clip(self.mix, 0.0, 1.0))

        # Feedback real para colas densas de hasta 24 segundos sin perder ganancia
        fb = float(np.clip(0.65 + (decay_time / 24.0) * 0.32, 0.40, 0.97))
        damp = float(np.clip(damping * 0.45, 0.01, 0.75))
        comb_norm = np.float32(np.sqrt(max(0.05, 1.0 - fb * fb)) * 0.34)

        max_allowed_p = int(0.500 * self.sample_rate)
        p_samples = max(0, min(max_allowed_p, int((predelay_ms / 1000.0) * self.sample_rate)))

        w1 = np.float32((1.0 + width) * 0.5)
        w2 = np.float32((1.0 - width) * 0.5)

        n_samples = len(stereo)
        max_chunk = min(2048, self.max_predelay - max_allowed_p)

        if n_samples <= max_chunk:
            out_stereo = self._process_chunk(
                stereo, fb, damp, comb_norm, p_samples, w1, w2, mix
            )
        else:
            out_stereo = np.empty((n_samples, 2), dtype=np.float32)
            for start in range(0, n_samples, max_chunk):
                end = min(start + max_chunk, n_samples)
                out_stereo[start:end] = self._process_chunk(
                    stereo[start:end], fb, damp, comb_norm, p_samples, w1, w2, mix
                )

        np.clip(out_stereo, -1.0, 1.0, out=out_stereo)

        if orig_ndim == 1:
            return ((out_stereo[:, 0] + out_stereo[:, 1]) * np.float32(0.5)).astype(data.dtype, copy=False)
        if orig_channels == 1:
            mono_out = (out_stereo[:, 0] + out_stereo[:, 1]) * np.float32(0.5)
            return mono_out[:, np.newaxis].astype(data.dtype, copy=False)
        return out_stereo.astype(data.dtype, copy=False)


class MicReverbConfigDialog(QDialog):
    def __init__(self, mic_num: int, dsp_processor, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Reverb Masiva y Densa - Micrófono {mic_num}")
        self.resize(380, 260)
        self.reverb = dsp_processor.stereo_reverb

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.chk_enabled = QCheckBox("Activar Reverb Masiva")
        self.chk_enabled.setChecked(self.reverb.enabled)

        self.spin_time = QDoubleSpinBox()
        self.spin_time.setRange(0.5, 24.0)
        self.spin_time.setSingleStep(0.5)
        self.spin_time.setDecimals(1)
        self.spin_time.setValue(float(self.reverb.decay_time))
        self.spin_time.setSuffix(" s")

        self.spin_damp = QSpinBox()
        self.spin_damp.setRange(0, 100)
        self.spin_damp.setValue(int(self.reverb.damping * 100))
        self.spin_damp.setSuffix(" %")

        self.spin_pre = QSpinBox()
        self.spin_pre.setRange(0, 500)
        self.spin_pre.setValue(int(self.reverb.predelay_ms))
        self.spin_pre.setSuffix(" ms")

        self.spin_width = QSpinBox()
        self.spin_width.setRange(0, 100)
        self.spin_width.setValue(int(self.reverb.width * 100))
        self.spin_width.setSuffix(" %")

        self.spin_mix = QSpinBox()
        self.spin_mix.setRange(0, 100)
        self.spin_mix.setValue(int(self.reverb.mix * 100))
        self.spin_mix.setSuffix(" %")

        form.addRow(self.chk_enabled)
        form.addRow("Tiempo de Decaimiento:", self.spin_time)
        form.addRow("Amortiguación (Damping):", self.spin_damp)
        form.addRow("Pre-delay:", self.spin_pre)
        form.addRow("Amplitud Estéreo:", self.spin_width)
        form.addRow("Nivel de Mezcla:", self.spin_mix)
        layout.addLayout(form)

        bbox = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        bbox.accepted.connect(self._save_and_close)
        bbox.rejected.connect(self.reject)
        layout.addWidget(bbox)

    def _save_and_close(self):
        self.reverb.enabled = self.chk_enabled.isChecked()
        self.reverb.decay_time = float(self.spin_time.value())
        self.reverb.damping = float(self.spin_damp.value()) / 100.0
        self.reverb.predelay_ms = float(self.spin_pre.value())
        self.reverb.width = float(self.spin_width.value()) / 100.0
        self.reverb.mix = float(self.spin_mix.value()) / 100.0
        self.accept()