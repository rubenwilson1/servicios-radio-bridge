"""Accessible configuration for the ten remote reception slots."""
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QFormLayout, QComboBox,
    QLineEdit, QDoubleSpinBox, QCheckBox, QDialogButtonBox, QLabel, QWidget)

from remote_pcm import OPUS_FORMATS, migrate_opus_bitrate

class RemoteReceptionDialog(QDialog):
    def __init__(self, router, destinations, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recepciones de audio remoto")
        self.router = router
        self.index = 0
        self.drafts = router.export_config()
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.slot = QComboBox()
        self.slot.setAccessibleName("Recepción remota")
        for i, receiver in enumerate(router.receivers):
            self.slot.addItem(f"{i+1}. {receiver.name}")
        form.addRow("Recepción", self.slot)
        self.name = QLineEdit()
        self.address = QLineEdit()
        self.fingerprint = QLineEdit()
        self.username = QLineEdit()
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.EchoMode.Password)
        self.mode = QComboBox()
        for label, value in (("Automática", "automatic"), ("Directa", "direct"), ("Puente", "bridge")):
            self.mode.addItem(label, value)
        self.bitrate = QComboBox()
        self.bitrate.setAccessibleName("Formato de audio solicitado")
        for rate in OPUS_FORMATS:
            self.bitrate.addItem(f"Opus {rate // 1000} kbps", rate)
        self.bridge_fields = {}
        self.form = form
        self.volume = QDoubleSpinBox()
        self.volume.setRange(0, 100)
        self.volume.setSuffix(" %")
        for label, widget in (("Nombre", self.name), ("Modo de conexión", self.mode), ("Dirección del servidor", self.address),
                              ("Usuario", self.username), ("Contraseña", self.token), ("Formato de audio solicitado", self.bitrate), ("Volumen", self.volume)):
            widget.setAccessibleName(label)
            form.addRow(label, widget)
        for key, label in (("bridge_host", "IP o nombre DNS del puente"),
                           ("bridge_port", "Puerto del puente"),
                           ("bridge_username", "Usuario del puente"),
                           ("bridge_password", "Contraseña del puente"),
                           ("bridge_room", "Identificador de conexión")):
            field = QLineEdit()
            field.setAccessibleName(label)
            if key == "bridge_password":
                field.setEchoMode(QLineEdit.EchoMode.Password)
            self.bridge_fields[key] = field
            form.addRow(label, field)
        self.silence_enabled = QCheckBox("Activar detector de silencio")
        self.silence_enabled.setAccessibleName("Activar detector de silencio")
        form.addRow(self.silence_enabled)
        self.silence_db = QDoubleSpinBox()
        self.silence_db.setRange(-90, -10)
        self.silence_db.setSuffix(" dBFS")
        self.silence_db.setAccessibleName("Umbral de silencio")
        form.addRow("Umbral de silencio", self.silence_db)
        self.silence_seconds = QDoubleSpinBox()
        self.silence_seconds.setRange(0.1, 60)
        self.silence_seconds.setSingleStep(0.1)
        self.silence_seconds.setSuffix(" segundos")
        self.silence_seconds.setAccessibleName("Duración del silencio")
        form.addRow("Duración del silencio", self.silence_seconds)
        self.silence_enabled.toggled.connect(self.silence_db.setEnabled)
        self.silence_enabled.toggled.connect(self.silence_seconds.setEnabled)
        self.fade_fields = {}
        for key, label in (("fade_in", "Fundido de entrada"), ("fade_out", "Fundido de salida")):
            field = QDoubleSpinBox()
            field.setRange(0, 30)
            field.setSingleStep(0.1)
            field.setSuffix(" segundos")
            field.setAccessibleName(label)
            form.addRow(label, field)
            self.fade_fields[key] = field
        self.mode.currentIndexChanged.connect(self.update_mode)
        self.checks = {}
        layout.addWidget(QLabel("Salidas de monitorización independiente"))
        self.monitor_checks = {}
        for key, label in destinations:
            if key in ("principal", "master2", "monitor", "monitor2") or key.startswith("encoder:"):
                check = QCheckBox(label)
                check.setAccessibleName("Monitorización por " + label)
                layout.addWidget(check)
                self.monitor_checks[key] = check
        if "recording" not in self.monitor_checks:
            check = QCheckBox("Grabación")
            check.setAccessibleName("Monitorización por Grabación")
            layout.addWidget(check)
            self.monitor_checks["recording"] = check
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Guardar")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Cancelar")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.slot.currentIndexChanged.connect(self.change_slot)
        self.load_slot()

    def update_mode(self, *args):
        mode = self.mode.currentData()
        self.form.setRowVisible(self.address, mode != "bridge")
        for field in self.bridge_fields.values():
            self.form.setRowVisible(field, mode != "direct")

    def save_slot(self):
        previous = self.drafts["receivers"][self.index]
        self.drafts["receivers"][self.index] = {
            **self.drafts["receivers"][self.index],
            **{key: field.text() if key == "bridge_password" else field.text().strip() for key, field in self.bridge_fields.items()},
            "name": self.name.text().strip() or f"Recepción remota {self.index+1}",
            "address": self.address.text().strip(),
            "token": self.token.text(),
            "username": self.username.text().strip(),
            "fingerprint": self.fingerprint.text().strip(),
            "mode": self.mode.currentData(),
            "bitrate": self.bitrate.currentData(),
            "monitor_destinations": [key for key, check in self.monitor_checks.items() if check.isChecked()],
            **{key: field.value() for key, field in self.fade_fields.items()},
            "volume": self.volume.value()/100,
            "silence_enabled": self.silence_enabled.isChecked(),
            "silence_db": self.silence_db.value(),
            "silence_seconds": self.silence_seconds.value(),
            "destinations": [key for key, check in self.checks.items() if check.isChecked()] if self.checks else self.drafts["receivers"][self.index].get("destinations", [])
        }

        current = self.drafts["receivers"][self.index]
        if any(str(previous.get(k, "")) != str(current.get(k, "")) for k in ("bridge_host", "bridge_port")):
            current["bridge_fingerprint"] = ""
        if any(str(previous.get(k, "")) != str(current.get(k, "")) for k in ("address", "bridge_host", "bridge_port", "bridge_room", "mode")):
            current["fingerprint"] = ""

    def load_slot(self):
        data = self.drafts["receivers"][self.index]
        for key, field in self.bridge_fields.items():
            field.setText(data.get(key, "8766" if key == "bridge_port" else ""))
        self.name.setText(data["name"])
        self.address.setText(data["address"])
        self.username.setText(data.get("username", ""))
        self.token.setText(data.get("token", "") if data.get("username") else "")
        self.fingerprint.setText(data.get("fingerprint", ""))
        self.fingerprint.hide()
        self.mode.setCurrentIndex(max(0, self.mode.findData(data["mode"])))
        self.bitrate.setCurrentIndex(max(0, self.bitrate.findData(migrate_opus_bitrate(data.get("bitrate", 128000)))))
        for key, check in self.monitor_checks.items():
            check.setChecked(key in data.get("monitor_destinations", []))
        self.update_mode()
        self.volume.setValue(data["volume"]*100)
        for key, field in self.fade_fields.items():
            field.setValue(data.get(key, 0))
        self.silence_enabled.setChecked(data.get("silence_enabled", False))
        self.silence_db.setValue(data.get("silence_db", -55))
        self.silence_seconds.setValue(data.get("silence_seconds", 2))
        self.silence_db.setEnabled(self.silence_enabled.isChecked())
        self.silence_seconds.setEnabled(self.silence_enabled.isChecked())
        for key, check in self.checks.items():
            check.setChecked(key in data["destinations"])

    def change_slot(self, index):
        self.save_slot()
        self.index = index
        self.load_slot()

    def accept(self):
        self.save_slot()
        super().accept()
