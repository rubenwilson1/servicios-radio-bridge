import numpy as np
from native_mixer import gate_envelope, scale_audio, gate_rms, process_noise_gate

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QFormLayout, QCheckBox,
    QDoubleSpinBox, QDialogButtonBox, QLabel
)
from PySide6.QtCore import Qt

try:
    from accessibility_manager import accessibility
except ImportError:
    accessibility = None


def _ensure_stereo_float32(audio_data) -> np.ndarray:
    data = np.ascontiguousarray(audio_data, dtype=np.float32)
    if data.ndim == 1:
        data = np.column_stack((data, data))
    elif data.ndim == 2 and data.shape[1] == 1:
        data = np.column_stack((data[:, 0], data[:, 0]))
    elif data.ndim == 2 and data.shape[1] > 2:
        data = np.ascontiguousarray(data[:, :2], dtype=np.float32)
    return data


class NoiseGateEffect:
    """Puerta de ruido estéreo en tiempo real con umbral, ataque, retención, liberación y rango."""

    def __init__(self, sample_rate: int = 44100):
        self.sample_rate = int(sample_rate)
        self.enabled = True
        self.threshold_db = -42.0
        self.attack_ms = 10.0
        self.hold_ms = 40.0
        self.release_ms = 180.0
        self.reduction_db = -80.0

        self._gate_gain = 0.0
        self._hold_samples = 0

    def reset(self):
        self._gate_gain = 0.0
        self._hold_samples = 0

    def process(self, audio_data: np.ndarray) -> np.ndarray:
        if not self.enabled or audio_data is None or len(audio_data) == 0:
            return audio_data

        data = _ensure_stereo_float32(audio_data)
        if data.size == 0:
            return data

        native = process_noise_gate(
            data, self.sample_rate, self.threshold_db, self.attack_ms, self.hold_ms,
            self.release_ms, self.reduction_db, self._gate_gain, self._hold_samples,
        )
        if native is not None:
            out, self._gate_gain, self._hold_samples = native
            return out

        rms = gate_rms(data)
        rms_db = 20.0 * np.log10(rms + 1e-12)

        floor_gain = 0.0 if self.reduction_db <= -79.5 else float(10.0 ** (self.reduction_db / 20.0))

        if rms_db >= self.threshold_db:
            target_gain = 1.0
            self._hold_samples = int((max(0.0, self.hold_ms) / 1000.0) * max(1, self.sample_rate))
        else:
            if self._hold_samples > 0:
                self._hold_samples = max(0, self._hold_samples - len(data))
                target_gain = 1.0
            else:
                target_gain = floor_gain

        block_len = len(data)
        dt = block_len / float(max(1, self.sample_rate))
        tau = (self.attack_ms if target_gain > self._gate_gain else self.release_ms) / 1000.0
        alpha = 1.0 - np.exp(-dt / max(tau, 0.001))

        g_start = self._gate_gain
        self._gate_gain += (target_gain - self._gate_gain) * alpha
        g_end = self._gate_gain

        if g_start == g_end:
            if g_end == 1.0:
                return data
            if g_end == 0.0:
                return np.zeros_like(data)
            return scale_audio(data, np.float32(g_end))

        return gate_envelope(data, g_start, g_end)


class MicGateConfigDialog(QDialog):
    """Diálogo accesible para configurar la puerta de ruido de un canal."""

    def __init__(self, mic_num: int, dsp_processor, parent=None):
        super().__init__(parent)
        self.mic_num = mic_num
        self.dsp_processor = dsp_processor
        self.gate = getattr(dsp_processor, "noise_gate", None)

        self.setWindowTitle(f"Puerta de Ruido - Micrófono {mic_num}")
        self.resize(420, 300)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.chk_enabled = QCheckBox("Activar Puerta de Ruido (Noise Gate)")
        self.chk_enabled.setChecked(bool(getattr(self.gate, "enabled", True)))

        self.spin_threshold = QDoubleSpinBox()
        self.spin_threshold.setRange(-80.0, 0.0)
        self.spin_threshold.setSingleStep(1.0)
        self.spin_threshold.setSuffix(" dB")
        self.spin_threshold.setValue(float(getattr(self.gate, "threshold_db", -42.0)))

        self.spin_attack = QDoubleSpinBox()
        self.spin_attack.setRange(1.0, 500.0)
        self.spin_attack.setSingleStep(1.0)
        self.spin_attack.setSuffix(" ms")
        self.spin_attack.setValue(float(getattr(self.gate, "attack_ms", 10.0)))

        self.spin_hold = QDoubleSpinBox()
        self.spin_hold.setRange(0.0, 1000.0)
        self.spin_hold.setSingleStep(10.0)
        self.spin_hold.setSuffix(" ms")
        self.spin_hold.setValue(float(getattr(self.gate, "hold_ms", 40.0)))

        self.spin_release = QDoubleSpinBox()
        self.spin_release.setRange(10.0, 2000.0)
        self.spin_release.setSingleStep(10.0)
        self.spin_release.setSuffix(" ms")
        self.spin_release.setValue(float(getattr(self.gate, "release_ms", 180.0)))

        self.spin_reduction = QDoubleSpinBox()
        self.spin_reduction.setRange(-80.0, 0.0)
        self.spin_reduction.setSingleStep(2.0)
        self.spin_reduction.setSuffix(" dB")
        self.spin_reduction.setValue(float(getattr(self.gate, "reduction_db", -80.0)))

        form.addRow(self.chk_enabled)
        form.addRow(QLabel("Umbral de apertura (Threshold):"), self.spin_threshold)
        form.addRow(QLabel("Ataque (Attack):"), self.spin_attack)
        form.addRow(QLabel("Retención (Hold):"), self.spin_hold)
        form.addRow(QLabel("Liberación (Release):"), self.spin_release)
        form.addRow(QLabel("Atenuación cerrada (-80 = silencio):"), self.spin_reduction)

        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        buttons.accepted.connect(self._apply_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _apply_and_accept(self):
        if self.gate is not None:
            self.gate.enabled = self.chk_enabled.isChecked()
            self.gate.threshold_db = self.spin_threshold.value()
            self.gate.attack_ms = self.spin_attack.value()
            self.gate.hold_ms = self.spin_hold.value()
            self.gate.release_ms = self.spin_release.value()
            self.gate.reduction_db = self.spin_reduction.value()

        if accessibility is not None:
            estado = "activada" if self.chk_enabled.isChecked() else "desactivada"
            accessibility.speak_player(
                f"Puerta de ruido de micrófono {self.mic_num} {estado}",
                interrupt=True
            )
        self.accept()