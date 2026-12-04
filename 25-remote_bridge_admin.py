"""Accessible administration panel for the Windows bridge service."""
import json
import hashlib
import ssl
import subprocess
import time
import os
from pathlib import Path
import win32service
from remote_bridge_credentials import Credentials
import win32serviceutil
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QApplication, QDialog, QVBoxLayout, QFormLayout,
    QLineEdit, QPushButton, QMessageBox, QPlainTextEdit, QInputDialog, QListWidget)

ROOT = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "ServiciosRadioBridge"
SERVICE = "ServiciosRadioBridge"

class BridgeAdmin(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Servicios Radio Bridge - Administración")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.fields = {}
        for label in ("Estado del servicio", "Puerto", "Huella SHA-256"):
            field = QLineEdit()
            field.setReadOnly(True)
            field.setAccessibleName(label)
            form.addRow(label, field)
            self.fields[label] = field
            if label == "Huella SHA-256":
                button = QPushButton("Copiar " + label.lower())
                button.clicked.connect(lambda checked=False, f=field: QApplication.clipboard().setText(f.text()))
                form.addRow("", button)
        for label, callback in (("Iniciar servicio", lambda: self.control("start")),
                                ("Detener servicio", lambda: self.control("stop")),
                                ("Reiniciar servicio", lambda: self.control("restart")),
                                ("Cambiar puerto", self.change_port),
                                ("Configurar puerto de distribución", self.configure_distribution),
                                ("Gestionar dominios de distribución", self.manage_domains),
                                ("Gestionar certificados SSL", self.manage_certificates),
                                ("Configurar certificados Let’s Encrypt", self.manage_acme),
                                ("Gestionar credenciales", self.manage_credentials),
                                ("Conexiones activas", self.show_connections),
                                ("Estadísticas de distribución", self.show_distribution_statistics),
                                ("Actualizar datos", self.refresh),
                                ("Consultar registro", self.show_log),
                                ("Cerrar", self.accept)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_status)
        self.timer.start(2000)
        self.refresh()

    def show_distribution_statistics(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Estadísticas de distribución")
        layout = QVBoxLayout(dialog)
        output = QPlainTextEdit()
        output.setReadOnly(True)
        output.setAccessibleName("Estadísticas de oyentes y tráfico")
        layout.addWidget(output)
        from PySide6.QtWidgets import QCheckBox
        automatic = QCheckBox("Actualizar automáticamente cada dos segundos")
        automatic.setChecked(True)
        layout.addWidget(automatic)
        def refresh(force=False):
            if not force and (not automatic.isChecked() or output.hasFocus()):
                return
            try:
                data = json.loads((ROOT / "distribution-statistics.json").read_text(encoding="utf-8"))
                if time.time() - data["updated"] > 10:
                    raise ValueError("Estadísticas desactualizadas")
                lines = [f"Oyentes totales: {data['listeners']}"]
                for origin in data["origins"]:
                    lines.append(f"Usuario: {origin['username']}; oyentes: {origin['listeners']}")
                    for mount in origin["mounts"]:
                        lines.append(f"  Montaje: {mount['mount']}; oyentes: {mount['listeners']}; "
                                     f"recepción: {mount.get('received_kbps', 0):.2f} kbps; "
                                     f"envío: {mount.get('sent_kbps', 0):.2f} kbps; "
                                     f"recibidos: {mount.get('received_bytes', 0)} bytes; "
                                     f"enviados: {mount.get('sent_bytes', 0)} bytes")
                value = "\n".join(lines)
            except Exception:
                value = "Estadísticas no disponibles. Compruebe el servicio de distribución."
            if output.toPlainText() != value:
                cursor = output.textCursor()
                position, anchor = cursor.position(), cursor.anchor()
                scroll = output.verticalScrollBar().value()
                output.setPlainText(value)
                from PySide6.QtGui import QTextCursor
                cursor = output.textCursor()
                limit = output.document().characterCount() - 1
                cursor.setPosition(min(anchor, limit))
                cursor.setPosition(min(position, limit), QTextCursor.MoveMode.KeepAnchor)
                output.setTextCursor(cursor)
                output.verticalScrollBar().setValue(scroll)
        button = QPushButton("Actualizar estadísticas")
        button.clicked.connect(lambda: refresh(True))
        layout.addWidget(button)
        close = QPushButton("Cerrar")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        timer.start(2000)
        refresh(True)
        dialog.exec()
        timer.stop()

    def refresh_status(self):
        try:
            state = win32serviceutil.QueryServiceStatus(SERVICE)[1]
            value = {win32service.SERVICE_RUNNING: "En ejecución",
                     win32service.SERVICE_STOPPED: "Detenido",
                     win32service.SERVICE_START_PENDING: "Iniciando",
                     win32service.SERVICE_STOP_PENDING: "Deteniendo"}.get(state, str(state))
        except Exception as exc:
            value = f"No disponible: {exc}"
        field = self.fields["Estado del servicio"]
        if field.text() != value:
            field.setText(value)

    def refresh(self):
        self.refresh_status()
        try:
            config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            self.fields["Puerto"].setText(str(config.get("port", 8766)))
            cert = (ROOT / "remote-cert.pem").read_text(encoding="ascii")
            self.fields["Huella SHA-256"].setText(hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest())
        except Exception as exc:
            QMessageBox.warning(self, "Configuración", str(exc))

    def control(self, action):
        try:
            if action == "start":
                win32serviceutil.StartService(SERVICE)
            elif action == "stop":
                win32serviceutil.StopService(SERVICE)
            else:
                win32serviceutil.RestartService(SERVICE, waitSeconds=15)
        except Exception as exc:
            QMessageBox.warning(self, "Servicio", str(exc))
        self.refresh_status()

    def change_port(self):
        try:
            path = ROOT / "config.json"
            original = path.read_text(encoding="utf-8")
            config = json.loads(original)
            old_port = int(config.get("port", 8766))
            port, accepted = QInputDialog.getInt(self, "Puerto de escucha",
                "Nuevo puerto TCP", old_port, 1, 65535)
            if not accepted or port == old_port:
                return
            if QMessageBox.question(self, "Cambiar puerto",
                "El servicio se reiniciará y las conexiones activas se interrumpirán. ¿Continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            running = win32serviceutil.QueryServiceStatus(SERVICE)[1] == win32service.SERVICE_RUNNING
            def firewall(value):
                subprocess.run(["netsh", "advfirewall", "firewall", "set", "rule",
                    "name=Servicios Radio Bridge", "new", f"localport={value}"], check=True,
                    capture_output=True)
            def save(value):
                temporary = path.with_suffix(".tmp")
                temporary.write_text(value, encoding="utf-8")
                os.replace(temporary, path)
            try:
                if running:
                    win32serviceutil.StopService(SERVICE)
                    win32serviceutil.WaitForServiceStatus(SERVICE, win32service.SERVICE_STOPPED, 30)
                config["port"] = port
                save(json.dumps(config, indent=2))
                firewall(port)
                if running:
                    win32serviceutil.StartService(SERVICE)
                    win32serviceutil.WaitForServiceStatus(SERVICE, win32service.SERVICE_RUNNING, 30)
            except Exception:
                save(original)
                firewall(old_port)
                if running and win32serviceutil.QueryServiceStatus(SERVICE)[1] == win32service.SERVICE_STOPPED:
                    win32serviceutil.StartService(SERVICE)
                raise
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, "Cambiar puerto", str(exc))

    def distribution_firewall(self, enabled, port):
        name = "Servicios Radio Bridge Distribution"
        command = ["netsh", "advfirewall", "firewall"]
        if enabled:
            result = subprocess.run(command + ["set", "rule", "name=" + name, "new",
                "dir=in", "action=allow", "protocol=TCP", "localport=" + str(port), "enable=yes"],
                capture_output=True)
            if result.returncode:
                subprocess.run(command + ["add", "rule", "name=" + name, "dir=in",
                    "action=allow", "protocol=TCP", "localport=" + str(port), "enable=yes"],
                    capture_output=True, check=True)
        else:
            subprocess.run(command + ["delete", "rule", "name=" + name], capture_output=True)

    def configure_distribution(self):
        try:
            path = ROOT / "config.json"
            config = json.loads(path.read_text(encoding="utf-8"))
            distribution = dict(config.get("distribution", {}))
            dialog = QDialog(self)
            dialog.setWindowTitle("Puerto de distribución HTTP y HTTPS")
            form = QFormLayout(dialog)
            from PySide6.QtWidgets import QCheckBox, QSpinBox, QDialogButtonBox
            enabled = QCheckBox("Activar distribución de emisiones")
            enabled.setChecked(bool(distribution.get("enabled")))
            form.addRow(enabled)
            port = QSpinBox()
            port.setRange(1, 65535)
            port.setValue(int(distribution.get("port", 8000)))
            port.setAccessibleName("Puerto compartido HTTP y HTTPS")
            form.addRow("Puerto compartido HTTP y HTTPS", port)
            buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
            buttons.button(QDialogButtonBox.Save).setText("Guardar")
            buttons.button(QDialogButtonBox.Cancel).setText("Cancelar")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            form.addRow(buttons)
            if not dialog.exec():
                return
            if enabled.isChecked() and port.value() == int(config.get("port", 8766)):
                raise ValueError("El puerto de distribución debe ser distinto del puerto de audio remoto")
            self.distribution_firewall(enabled.isChecked(), port.value())
            distribution.update(enabled=enabled.isChecked(), port=port.value())
            config["distribution"] = distribution
            temporary = path.with_suffix(".distribution.tmp")
            temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
            os.replace(temporary, path)
            QMessageBox.information(self, "Distribución", "Configuración guardada. Regla del cortafuegos actualizada. El servicio aplicará la distribución automáticamente, sin reiniciar el puente.")
        except Exception as exc:
            QMessageBox.warning(self, "Distribución", str(exc))

    def acme_firewall(self, enabled):
        name = "Servicios Radio Bridge ACME HTTP-01"
        command = ["netsh", "advfirewall", "firewall"]
        if enabled:
            result = subprocess.run(command + ["set", "rule", "name=" + name, "new",
                "dir=in", "action=allow", "protocol=TCP", "localport=80", "enable=yes"],
                capture_output=True)
            if result.returncode:
                subprocess.run(command + ["add", "rule", "name=" + name, "dir=in",
                    "action=allow", "protocol=TCP", "localport=80", "enable=yes"],
                    capture_output=True, check=True)
        else:
            subprocess.run(command + ["delete", "rule", "name=" + name], capture_output=True)

    def manage_acme(self):
        from PySide6.QtWidgets import QFileDialog, QCheckBox, QDialogButtonBox
        from remote_bridge_http_tls import normalize_host
        path = ROOT / "config.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            acme = config.setdefault("distribution", {}).setdefault("acme", {})
            dialog = QDialog(self)
            dialog.setWindowTitle("Certificados Let's Encrypt")
            layout = QVBoxLayout(dialog)
            form = QFormLayout()
            layout.addLayout(form)
            from remote_bridge_http_acme import resolve_acme_executable
            executable = QLineEdit(resolve_acme_executable(acme.get("executable", "")))
            executable.setAccessibleName("Ruta del cliente ACME lego")
            form.addRow("Cliente ACME lego", executable)
            browse = QPushButton("Examinar cliente ACME")
            def choose():
                value, _ = QFileDialog.getOpenFileName(dialog, "Cliente ACME", "", "Ejecutables (*.exe);;Todos (*)")
                if value:
                    executable.setText(value)
            browse.clicked.connect(choose)
            form.addRow(browse)
            entries = QListWidget()
            entries.setAccessibleName("Certificados automáticos configurados")
            layout.addWidget(entries)
            records = [dict(item) for item in acme.get("entries", [])]
            def refresh():
                entries.clear()
                for item in records:
                    entries.addItem(item["host"] + " — " + ("Activado" if item.get("enabled") else "Desactivado"))
            def edit(add=False):
                index = -1 if add else entries.currentRow()
                if not add and index < 0:
                    return
                item = records[index] if index >= 0 else {}
                child = QDialog(dialog)
                child.setWindowTitle("Certificado automático")
                fields = QFormLayout(child)
                host = QLineEdit(item.get("host", ""))
                email = QLineEdit(item.get("email", ""))
                host.setAccessibleName("Dominio o dirección IP")
                email.setAccessibleName("Correo electrónico")
                fields.addRow("Dominio o dirección IP", host)
                fields.addRow("Correo electrónico", email)
                enabled = QCheckBox("Activar solicitud y renovación automática")
                enabled.setChecked(item.get("enabled", True))
                fields.addRow(enabled)
                terms = QCheckBox("Acepto los términos de Let's Encrypt")
                terms.setChecked(item.get("accept_tos", False))
                fields.addRow(terms)
                buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
                buttons.accepted.connect(child.accept)
                buttons.rejected.connect(child.reject)
                fields.addRow(buttons)
                if not child.exec():
                    return
                try:
                    name = normalize_host(host.text())
                    if not name or (enabled.isChecked() and (not email.text().strip() or not terms.isChecked())):
                        raise ValueError("Indique nombre, correo y aceptación de términos")
                    if any(i != index and r["host"] == name for i, r in enumerate(records)):
                        raise ValueError("Nombre duplicado")
                    value = dict(host=name, email=email.text().strip(), enabled=enabled.isChecked(), accept_tos=terms.isChecked())
                    if index < 0:
                        records.append(value)
                    else:
                        records[index] = value
                    refresh()
                except Exception as exc:
                    QMessageBox.warning(dialog, "Let's Encrypt", str(exc))
            def remove():
                index = entries.currentRow()
                if index >= 0:
                    records.pop(index)
                    refresh()
            for label, callback in (("Añadir certificado automático", lambda: edit(True)), ("Editar certificado automático", lambda: edit()), ("Eliminar certificado automático", remove)):
                button = QPushButton(label)
                button.clicked.connect(callback)
                layout.addWidget(button)
            buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            refresh()
            if not dialog.exec():
                return
            if any(item.get("enabled") for item in records) and not Path(executable.text()).is_file():
                raise ValueError("Seleccione un cliente ACME válido")
            self.acme_firewall(any(item.get("enabled") for item in records))
            acme.update(executable=executable.text(), entries=records)
            temporary = path.with_suffix(".acme.tmp")
            temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
            os.replace(temporary, path)
            QMessageBox.information(self, "Let's Encrypt", "Configuración guardada. La lista se actualizará automáticamente. HTTP-01 requiere acceso público al puerto TCP 80.")
        except Exception as exc:
            QMessageBox.warning(self, "Let's Encrypt", str(exc))

    def manage_certificates(self):
        from PySide6.QtWidgets import QFileDialog
        from remote_bridge_http_tls import normalize_host
        dialog = QDialog(self)
        dialog.setWindowTitle("Certificados SSL de distribución")
        layout = QVBoxLayout(dialog)
        entries = QListWidget()
        entries.setAccessibleName("Certificados SSL por dominio o IP")
        layout.addWidget(entries)
        path = ROOT / "config.json"
        def read():
            return json.loads(path.read_text(encoding="utf-8"))
        def refresh():
            entries.clear()
            for item in read().get("distribution", {}).get("certificates", []):
                entries.addItem(item["host"] + " — " + item["certificate"])
                entries.item(entries.count()-1).setData(256, item["host"])
        def change(remove=False):
            try:
                config = read()
                distribution = config.setdefault("distribution", {})
                certificates = distribution.setdefault("certificates", [])
                selected = entries.currentItem()
                old = selected.data(256) if selected else None
                if remove:
                    if not old or QMessageBox.question(dialog, "Eliminar certificado", "¿Eliminar la asociación seleccionada?") != QMessageBox.StandardButton.Yes:
                        return
                    certificates[:] = [item for item in certificates if item["host"] != old]
                else:
                    host, ok = QInputDialog.getText(dialog, "Certificado SSL", "Dominio o dirección IP", text=old or "")
                    if not ok:
                        return
                    host = normalize_host(host)
                    cert, _ = QFileDialog.getOpenFileName(dialog, "Seleccionar certificado", "", "Certificados (*.pem *.crt);;Todos (*)")
                    if not cert:
                        return
                    key, _ = QFileDialog.getOpenFileName(dialog, "Seleccionar clave privada", "", "Claves (*.pem *.key);;Todos (*)")
                    if not key:
                        return
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(cert, key)
                    certificates[:] = [item for item in certificates if item["host"] not in (old, host)]
                    certificates.append(dict(host=host, certificate=cert, key=key))
                temporary = path.with_suffix(".certificates.tmp")
                temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
                os.replace(temporary, path)
                refresh()
                QMessageBox.information(dialog, "SSL", "Configuración guardada. Los certificados personalizados se recargarán automáticamente.")
            except Exception as exc:
                QMessageBox.warning(dialog, "SSL", str(exc))
        for label, callback in (("Añadir certificado", lambda: (entries.setCurrentRow(-1), change())),
                                ("Editar certificado", lambda: change()),
                                ("Eliminar certificado", lambda: change(True)),
                                ("Cerrar", dialog.accept)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        refresh()
        dialog.exec()

    def manage_domains(self):
        from remote_bridge_http_tls import normalize_host
        dialog = QDialog(self)
        dialog.setWindowTitle("Dominios de distribución")
        layout = QVBoxLayout(dialog)
        entries = QListWidget()
        entries.setAccessibleName("Dominios y usuarios asociados")
        layout.addWidget(entries)
        path = ROOT / "config.json"
        def read():
            return json.loads(path.read_text(encoding="utf-8"))
        def refresh():
            entries.clear()
            for host, user in sorted(read().get("distribution", {}).get("domains", {}).items()):
                entries.addItem(f"{host} — {user}")
                entries.item(entries.count()-1).setData(256, host)
        def change(remove=False):
            try:
                config = read()
                domains = config.setdefault("distribution", {}).setdefault("domains", {})
                item = entries.currentItem()
                old = item.data(256) if item else None
                if remove:
                    if not old:
                        return
                    if QMessageBox.question(dialog, "Eliminar dominio", f"¿Eliminar {old}?") != QMessageBox.StandardButton.Yes:
                        return
                    domains.pop(old, None)
                else:
                    host, ok = QInputDialog.getText(dialog, "Dominio", "Dominio o subdominio", text=old or "")
                    if not ok:
                        return
                    host = normalize_host(host)
                    users = sorted(name for name, data in Credentials(ROOT).read().items() if data.get("password_digest"))
                    if not users:
                        raise ValueError("Cree primero una credencial")
                    user, ok = QInputDialog.getItem(dialog, "Usuario", "Usuario asociado", users, 0, False)
                    if not ok:
                        return
                    if host in domains and host != old:
                        raise ValueError("El dominio ya está asociado")
                    if old and old != host:
                        domains.pop(old, None)
                    domains[host] = user
                temporary = path.with_suffix(".domains.tmp")
                temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
                os.replace(temporary, path)
                refresh()
            except Exception as exc:
                QMessageBox.warning(dialog, "Dominios", str(exc))
        for label, callback in (("Añadir dominio", lambda: (entries.clearSelection(), entries.setCurrentRow(-1), change())),
                                ("Editar dominio seleccionado", lambda: change()),
                                ("Eliminar dominio seleccionado", lambda: change(True)),
                                ("Cerrar", dialog.accept)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        refresh()
        dialog.exec()

    def manage_credentials(self):
        store = Credentials(ROOT)
        dialog = QDialog(self)
        dialog.setWindowTitle("Credenciales de emisoras")
        layout = QVBoxLayout(dialog)
        entries = QListWidget()
        entries.setAccessibleName("Credenciales de emisoras y estado")
        layout.addWidget(entries)
        def refresh():
            entries.clear()
            for name, data in sorted(store.read().items()):
                if not data.get("password_digest"):
                    continue
                entries.addItem(f"{name} — {'Activada' if data.get('enabled') else 'Desactivada'} — Publicación {'permitida' if data.get('distribution') else 'denegada'}")
                entries.item(entries.count()-1).setData(256, name)
        def create():
            name, ok = QInputDialog.getText(dialog, "Nueva credencial", "Nombre de la emisora")
            if not ok:
                return
            try:
                password, accepted = QInputDialog.getText(dialog, "Contraseña", "Contraseña del usuario", QLineEdit.EchoMode.Password)
                if not accepted:
                    return
                store.put_user(name, password)
                refresh()
            except Exception as exc:
                QMessageBox.warning(dialog, "Credenciales", str(exc))
        def toggle(enabled):
            item = entries.currentItem()
            if item is None:
                return
            try:
                name = item.data(256)
                store.set_enabled(name, enabled)
                refresh()
            except Exception as exc:
                QMessageBox.warning(dialog, "Credenciales", str(exc))
        def publication(enabled):
            item = entries.currentItem()
            if item is None:
                return
            name = item.data(256)
            try:
                store.set_distribution(name, enabled)
                refresh()
                for index in range(entries.count()):
                    if entries.item(index).data(256) == name:
                        entries.setCurrentRow(index)
                        break
            except Exception as exc:
                QMessageBox.warning(dialog, "Permisos de publicación", str(exc))
        for label, callback in (("Crear credencial", create),
                                ("Permitir publicación de emisiones", lambda: publication(True)),
                                ("Retirar permiso de publicación", lambda: publication(False)),
                                ("Activar credencial", lambda: toggle(True)),
                                ("Desactivar credencial", lambda: toggle(False)),
                                ("Cerrar", dialog.accept)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            layout.addWidget(button)
        try:
            refresh()
        except Exception as exc:
            QMessageBox.warning(dialog, "Credenciales", str(exc))
            return
        dialog.exec()

    def show_connections(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Conexiones activas del servidor puente")
        layout = QVBoxLayout(dialog)
        summary = QLineEdit()
        summary.setReadOnly(True)
        summary.setAccessibleName("Resumen de conexiones y ancho de banda")
        layout.addWidget(summary)
        entries = QListWidget()
        entries.setAccessibleName("Conexiones activas")
        layout.addWidget(entries)
        previous = [None, None]
        def refresh():
            try:
                if win32serviceutil.QueryServiceStatus(SERVICE)[1] != win32service.SERVICE_RUNNING:
                    raise RuntimeError("Servicio detenido")
                path = ROOT / "status.json"
                if time.time() - path.stat().st_mtime > 10:
                    raise RuntimeError("Estadísticas no actualizadas")
                data = json.loads(path.read_text(encoding="utf-8"))
                now = time.monotonic()
                total = int(data["total_bytes"])
                rate = None
                if previous[0] is not None and total >= previous[1] and now > previous[0]:
                    rate = (total - previous[1]) * 8 / (now - previous[0]) / 1000
                previous[:] = [now, total]
                connections = data["connections"]
                bandwidth = f"{rate:.1f} kbps" if rate is not None else "calculando"
                message = f"Activas: {len(connections)}; pendientes: {data['pending']}; tráfico: {bandwidth}"
                if summary.text() != message:
                    summary.setText(message)
                existing = {entries.item(i).data(256): entries.item(i) for i in range(entries.count())}
                active = set()
                for item in connections:
                    ident = item["id"]
                    active.add(ident)
                    label = f"{ident[:12]}: enviados {item['sent_bytes']/1024:.1f} KiB; recibidos {item['received_bytes']/1024:.1f} KiB"
                    if ident in existing:
                        if existing[ident].text() != label:
                            existing[ident].setText(label)
                    else:
                        entries.addItem(label)
                        entries.item(entries.count()-1).setData(256, ident)
                for ident, item in existing.items():
                    if ident not in active:
                        entries.takeItem(entries.row(item))
            except Exception as exc:
                summary.setText(str(exc))
                entries.clear()
                previous[:] = [None, None]
        def disconnect_selected():
            item = entries.currentItem()
            if item is None:
                return
            ident = item.data(256)
            if QMessageBox.question(dialog, 'Desconectar cliente', '¿Cerrar únicamente la conexión seleccionada?', QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            try:
                if len(ident) != 32 or any(c not in '0123456789abcdef' for c in ident):
                    raise ValueError('Identificador inválido')
                requests = ROOT / 'disconnect'
                requests.mkdir(exist_ok=True)
                (requests / (ident + '.request')).touch()
            except Exception as exc:
                QMessageBox.warning(dialog, 'Desconectar cliente', str(exc))
        disconnect = QPushButton('Desconectar conexión seleccionada')
        disconnect.clicked.connect(disconnect_selected)
        layout.addWidget(disconnect)
        timer = QTimer(dialog)
        timer.timeout.connect(refresh)
        timer.start(2000)
        close = QPushButton("Cerrar")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        refresh()
        dialog.exec()
        timer.stop()

    def show_log(self):
        try:
            with (ROOT / "error.log").open("rb") as stream:
                stream.seek(max(0, stream.seek(0, 2) - 262144))
                content = stream.read().decode("utf-8", errors="replace")
        except Exception as exc:
            QMessageBox.warning(self, "Registro", str(exc))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Registro del servidor puente")
        layout = QVBoxLayout(dialog)
        field = QPlainTextEdit(content)
        field.setAccessibleName("Registro del servidor puente")
        field.setReadOnly(True)
        layout.addWidget(field)
        close = QPushButton("Cerrar")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

if __name__ == "__main__":
    import sys
    app = QApplication(sys.argv)
    window = BridgeAdmin()
    window.show()
    sys.exit(app.exec())
