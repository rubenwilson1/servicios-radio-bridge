import logging
import sys
import numpy as np
from native_mixer import generate_dtmf_native
import sounddevice as sd
from PySide6.QtWidgets import QDialog, QVBoxLayout, QLabel, QGridLayout, QPushButton, QCheckBox, QDialogButtonBox, QListWidgetItem
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from accessibility_manager import accessibility
from audio_devices import audio_config

class DTMFGenerator:
    def __init__(self, sample_rate=44100):
        self.sample_rate = sample_rate
        self.row_frequencies = [697, 770, 852, 941]
        self.col_frequencies = [1209, 1336, 1477, 1633]
        
        self.key_mapping = {
            '1': (0, 0), '2': (0, 1), '3': (0, 2), 'A': (0, 3),
            '4': (1, 0), '5': (1, 1), '6': (1, 2), 'B': (1, 3),
            '7': (2, 0), '8': (2, 1), '9': (2, 2), 'C': (2, 3),
            '*': (3, 0), '0': (3, 1), '#': (3, 2), 'D': (3, 3)
        }

    def generate_tone(self, key: str, duration_sec: float = 0.25) -> np.ndarray:
        key = str(key).upper()
        if key not in self.key_mapping:
            return np.zeros(int(self.sample_rate * duration_sec), dtype=np.float32)
        
        row_idx, col_idx = self.key_mapping[key]
        f_row = self.row_frequencies[row_idx]
        f_col = self.col_frequencies[col_idx]
        
        native = generate_dtmf_native(int(self.sample_rate * duration_sec), duration_sec, f_row, f_col, int(.01 * self.sample_rate))
        if native is not None:
            return native
        t = np.linspace(0, duration_sec, int(self.sample_rate * duration_sec), endpoint=False)
        tone = 0.5 * np.sin(2 * np.pi * f_row * t) + 0.5 * np.sin(2 * np.pi * f_col * t)
        
        envelope = np.ones_like(tone)
        fade_len = int(0.01 * self.sample_rate)
        if len(envelope) > 2 * fade_len:
            envelope[:fade_len] = np.linspace(0, 1, fade_len)
            envelope[-fade_len:] = np.linspace(1, 0, fade_len)
            
        return (tone * envelope).astype(np.float32)

    def play_tone(self, key: str, device_id: int = -1, duration_sec: float = 0.25):
        try:
            audio = self.generate_tone(key, duration_sec)
            audio = np.column_stack((audio, audio))
            target_dev = device_id if (device_id is not None and device_id >= 0) else None
            sd.play(audio, samplerate=self.sample_rate, device=target_dev)
        except Exception as e:
            logging.getLogger(__name__).error("Error interno: %s en línea %s", sys.exc_info()[0].__name__, sys.exc_info()[2].tb_lineno if sys.exc_info()[2] else "?")
            print(f"Error reproduciendo tono DTMF {key}: {e}")

class DTMFGeneratorDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Generador de Tonos DTMF - Servicios de Radio Broadcaster")
        self.resize(380, 320)
        
        layout = QVBoxLayout(self)
        self.lbl_info = QLabel("Haz clic en un tono DTMF para emitirlo:")
        layout.addWidget(self.lbl_info)

        grid_layout = QGridLayout()
        keys = [
            ['1', '2', '3', 'A'],
            ['4', '5', '6', 'B'],
            ['7', '8', '9', 'C'],
            ['*', '0', '#', 'D']
        ]

        self.dtmf = DTMFGenerator()

        for r_idx, row in enumerate(keys):
            for c_idx, key in enumerate(row):
                btn = QPushButton(key)
                btn.setFont(QFont("Arial", 14, QFont.Bold))
                btn.setAccessibleName(f"Tono DTMF {key}")
                btn.clicked.connect(lambda checked=False, k=key: self._on_dtmf_clicked(k))
                grid_layout.addWidget(btn, r_idx, c_idx)

        layout.addLayout(grid_layout)
        
        self.chk_insert = QCheckBox("Insertar también comando en el Reproductor Principal al pulsar")
        layout.addWidget(self.chk_insert)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, Qt.Horizontal, self)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)

    def _on_dtmf_clicked(self, key):
        dev_id = getattr(audio_config, 'master1_device_id', -1)
        self.dtmf.play_tone(key, dev_id)
        accessibility.speak_player(f"Tono DTMF {key} emitido", interrupt=True)
        if self.chk_insert and self.chk_insert.isChecked() and self.parent() and hasattr(self.parent(), 'list_tracks'):
            item = QListWidgetItem(f"[DTMF: {key}]")
            self.parent().list_tracks.addItem(item)
