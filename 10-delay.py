import numpy as np
from native_mixer import stereo_delay_into
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QFormLayout, QSpinBox,
    QCheckBox, QDialogButtonBox
)


class StereoDelayEffect:
    def __init__(self, sample_rate=44100, max_delay_ms=1500):
        self.sample_rate = int(sample_rate)
        self.max_delay_ms = int(max_delay_ms)
        self.enabled = False
        self.delay_left_ms, self.delay_right_ms = 180.0, 320.0
        self.feedback, self.mix = 0.35, 0.30
        self.max_samples = int((self.max_delay_ms / 1000.0) * self.sample_rate) + 4096
        self.buf_l = self.buf_r = None
        self.pos = 0

    def reset(self):
        if self.buf_l is not None:
            self.buf_l.fill(0.0)
            self.buf_r.fill(0.0)
        self.pos = 0

    def _ensure_capacity(self, req):
        if self.buf_l is None or req >= self.max_samples:
            self.max_samples = max(self.max_samples, req + 4096)
            self.buf_l = np.zeros(self.max_samples, dtype=np.float32)
            self.buf_r = np.zeros(self.max_samples, dtype=np.float32)
            self.pos = 0

    @staticmethod
    def _proc_ch(in_ch, buf, pos, d, fb, mix, out=None):
        n, M = len(in_ch), len(buf)
        if out is None:
            out = np.empty(n, dtype=np.float32)
        dry, wet, fb = np.float32(1.0 - mix), np.float32(mix), np.float32(fb)
        p, w = 0, pos
        while p < n:
            k = min(d, n - p)
            r = (w - d) % M
            del_c = buf[r:r + k].copy() if r + k <= M else np.concatenate((buf[r:], buf[:k - (M - r)]))
            in_c = in_ch[p:p + k]
            val = in_c + del_c * fb
            if w + k <= M:
                buf[w:w + k] = val
            else:
                f = M - w
                buf[w:], buf[:k - f] = val[:f], val[f:]
            out[p:p + k] = in_c * dry + del_c * wet
            w, p = (w + k) % M, p + k
        return out

    def process(self, data):
        if not self.enabled or data is None or len(data) == 0:
            return data
        arr = np.ascontiguousarray(data, dtype=np.float32)
        if arr.ndim == 1:
            arr = np.column_stack((arr, arr))
        elif arr.shape[1] < 2:
            arr = np.column_stack((arr[:, 0], arr[:, 0]))
        n = len(arr)
        dl = max(1, int((self.delay_left_ms / 1000.0) * self.sample_rate))
        dr = max(1, int((self.delay_right_ms / 1000.0) * self.sample_rate))
        self._ensure_capacity(max(dl, dr) + 1)
        dl, dr = min(dl, self.max_samples - 1), min(dr, self.max_samples - 1)
        fb, mix = float(np.clip(self.feedback, 0.0, 0.95)), float(np.clip(self.mix, 0.0, 1.0))
        out = np.empty((n, 2), dtype=np.float32)
        if not stereo_delay_into(out, arr, self.buf_l, self.buf_r, self.pos, dl, dr, fb, mix):
            self._proc_ch(arr[:, 0], self.buf_l, self.pos, dl, fb, mix, out[:, 0])
            self._proc_ch(arr[:, 1], self.buf_r, self.pos, dr, fb, mix, out[:, 1])
        self.pos = (self.pos + n) % self.max_samples
        return out


class MicDelayConfigDialog(QDialog):
    def __init__(self, mic_num: int, dsp_processor, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Efecto Delay - Micrófono {mic_num}")
        self.resize(360, 240)
        self.delay = dsp_processor.stereo_delay
        layout, form = QVBoxLayout(self), QFormLayout()
        self.chk_enabled = QCheckBox("Activar Delay")
        self.chk_enabled.setChecked(bool(self.delay.enabled))
        self.spin_l, self.spin_r = QSpinBox(), QSpinBox()
        for s, val in ((self.spin_l, self.delay.delay_left_ms), (self.spin_r, self.delay.delay_right_ms)):
            s.setRange(10, 1500)
            s.setValue(int(val))
            s.setSuffix(" ms")
        self.spin_fb, self.spin_mix = QSpinBox(), QSpinBox()
        self.spin_fb.setRange(0, 95)
        self.spin_fb.setValue(int(round(self.delay.feedback * 100)))
        self.spin_fb.setSuffix(" %")
        self.spin_mix.setRange(0, 100)
        self.spin_mix.setValue(int(round(self.delay.mix * 100)))
        self.spin_mix.setSuffix(" %")
        form.addRow(self.chk_enabled)
        form.addRow("Retardo Izquierdo:", self.spin_l)
        form.addRow("Retardo Derecho:", self.spin_r)
        form.addRow("Feedback (Repeticiones):", self.spin_fb)
        form.addRow("Mezcla (Mix):", self.spin_mix)
        layout.addLayout(form)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def accept(self):
        self.delay.enabled = self.chk_enabled.isChecked()
        self.delay.delay_left_ms = float(self.spin_l.value())
        self.delay.delay_right_ms = float(self.spin_r.value())
        self.delay.feedback = self.spin_fb.value() / 100.0
        self.delay.mix = self.spin_mix.value() / 100.0
        if not self.delay.enabled:
            self.delay.reset()
        super().accept()