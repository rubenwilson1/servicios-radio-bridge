from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QLabel, QListWidget, QPushButton, 
    QDialogButtonBox, QFormLayout, QComboBox, QLineEdit, 
    QTimeEdit, QFileDialog
)
from PySide6.QtCore import Qt, QTime
from accessibility_manager import accessibility

class SchedulerEventDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Configurar Evento Programado - Servicios de Radio")
        self.resize(450, 320)
        
        layout = QFormLayout(self)
        
        self.time_edit = QTimeEdit()
        self.time_edit.setTime(QTime.currentTime())
        self.time_edit.setAccessibleName("Hora del evento")

        self.txt_name = QLineEdit()
        self.txt_name.setPlaceholderText("Nombre del evento")
        self.txt_name.setAccessibleName("Nombre del evento")

        self.combo_action = QComboBox()
        self.combo_action.addItems([
            "Reproducir Archivo de Audio...",
            "Insertar / Reproducir Locución Horaria",
            "Eliminar Pista Seleccionada",
            "Vaciar Reproductor Principal",
            "Reproducir Pista / Escaleta Automática"
        ])
        self.combo_action.setAccessibleName("Acción del evento")
        self.combo_action.currentIndexChanged.connect(self._on_action_changed)

        self.txt_param = QLineEdit()
        self.txt_param.setPlaceholderText("Ruta del archivo o parámetro opcional")
        self.btn_browse = QPushButton("Examinar...")
        self.btn_browse.clicked.connect(self._browse_file)

        param_layout = QVBoxLayout()
        param_layout.addWidget(self.txt_param)
        param_layout.addWidget(self.btn_browse)

        layout.addRow(QLabel("Hora de Ejecución:"), self.time_edit)
        layout.addRow(QLabel("Nombre del Evento:"), self.txt_name)
        layout.addRow(QLabel("Acción (Menú Lista):"), self.combo_action)
        layout.addRow(QLabel("Parámetro / Archivo:"), param_layout)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

        self._on_action_changed(0)

    def _on_action_changed(self, idx):
        if idx == 0:
            self.txt_param.setEnabled(True)
            self.btn_browse.setEnabled(True)
        elif idx == 1:
            self.txt_param.setEnabled(True)
            self.txt_param.setPlaceholderText("Carpeta de locuciones horarias (opcional)")
            self.btn_browse.setEnabled(True)
        else:
            self.txt_param.setEnabled(False)
            self.txt_param.clear()
            self.btn_browse.setEnabled(False)

    def _browse_file(self):
        if self.combo_action.currentIndex() == 0:
            f, _ = QFileDialog.getOpenFileName(self, "Seleccionar Archivo de Audio", "", "Audio (*.mp3 *.wav *.aac *.flac *.ogg)")
            if f:
                self.txt_param.setText(f)
        elif self.combo_action.currentIndex() == 1:
            d = QFileDialog.getExistingDirectory(self, "Seleccionar Carpeta de Locuciones Horarias")
            if d:
                self.txt_param.setText(d)

    def get_event_data(self):
        return {
            "time": self.time_edit.time().toString("HH:mm"),
            "name": self.txt_name.text().strip() or "Evento sin nombre",
            "action": self.combo_action.currentText(),
            "param": self.txt_param.text().strip()
        }

class RadioScheduler(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Planificador de Eventos - Servicios de Radio Broadcaster")
        self.resize(600, 450)
        
        layout = QVBoxLayout(self)
        self.lbl = QLabel("Eventos Programados en el Reproductor Principal:")
        layout.addWidget(self.lbl)

        self.list_events = QListWidget()
        self.events_data = []

        self._add_raw_event("08:00", "Noticieros de la Mañana", "Reproducir Archivo de Audio...", "")
        self._add_raw_event("14:00", "Informativo Meridiano", "Insertar / Reproducir Locución Horaria", "")
        self._add_raw_event("23:59", "Limpieza Nocturna", "Vaciar Reproductor Principal", "")

        layout.addWidget(self.list_events)

        btn_layout = QVBoxLayout()
        self.btn_add = QPushButton("Añadir Nuevo Evento...")
        self.btn_add.clicked.connect(self._add_event)
        
        self.btn_remove = QPushButton("Eliminar Evento Seleccionado")
        self.btn_remove.clicked.connect(self._remove_event)

        btn_layout.addWidget(self.btn_add)
        btn_layout.addWidget(self.btn_remove)
        layout.addLayout(btn_layout)

        buttons = QDialogButtonBox(QDialogButtonBox.Close, Qt.Horizontal, self)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)

    def _add_raw_event(self, time_str, name, action, param):
        ev = {"time": time_str, "name": name, "action": action, "param": param}
        self.events_data.append(ev)
        display_str = f"{time_str} - {name} [{action}]"
        if param:
            display_str += f" ({param})"
        self.list_events.addItem(display_str)

    def _add_event(self):
        dlg = SchedulerEventDialog(self)
        if dlg.exec() == QDialog.Accepted:
            data = dlg.get_event_data()
            self.events_data.append(data)
            item_str = f"{data['time']} - {data['name']} [{data['action']}]"
            if data['param']:
                item_str += f" ({data['param']})"
            self.list_events.addItem(item_str)
            accessibility.speak_player("Evento programado añadido", interrupt=True)

    def _remove_event(self):
        row = self.list_events.currentRow()
        if row >= 0:
            self.list_events.takeItem(row)
            if row < len(self.events_data):
                self.events_data.pop(row)
            accessibility.speak_player("Evento programado eliminado", interrupt=True)
        else:
            accessibility.speak_player("Selecciona un evento para eliminar", interrupt=True)
