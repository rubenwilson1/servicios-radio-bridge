"""Panel web del Bridge. Uso (sin interfaz gráfica, por SSH):

  python -m webpanel setup            crea el administrador, muestra el secreto TOTP y los códigos de recuperación
  python -m webpanel reset-password   cambia la contraseña y genera TOTP y códigos nuevos
  python -m webpanel block IP         bloquea una IP o red (CIDR) sin caducidad
  python -m webpanel unblock IP       la desbloquea
  python -m webpanel blocked          lista las bloqueadas
  python -m webpanel run              arranca el panel (HTTPS obligatorio)

Configuración: SRB_STATE_DIR/panel-config.json  {"host": "127.0.0.1", "port": 2000,
"certificate": ".../panel-cert.pem", "key": ".../panel-key.pem"}.
Variables SRB_PANEL_HOST y SRB_PANEL_PORT tienen prioridad. Sin certificado se crea uno autofirmado.
"""
import getpass
import json
import logging
import os
import sys
from pathlib import Path

import remote_ip_block
from . import security, state
from .app import Panel, serve

ACCOUNT = "admin"


def config(root):
    data = state.read_json(root / "panel-config.json", {})
    host = os.environ.get("SRB_PANEL_HOST") or data.get("host") or "127.0.0.1"
    port = int(os.environ.get("SRB_PANEL_PORT") or data.get("port") or 2000)
    cert = Path(data.get("certificate") or root / "panel-cert.pem")
    key = Path(data.get("key") or root / "panel-key.pem")
    return host, port, cert, key


def setup(root, reset=False):
    store = state.AdminStore(root)
    if store.read() and not reset:
        print("Ya existe un administrador. Usa reset-password para cambiarlo.")
        return 1
    name = input("Usuario del panel [admin]: ").strip() or ACCOUNT
    while True:
        password = getpass.getpass("Contraseña (mínimo 12 caracteres): ")
        try:
            record = security.hash_password(password)
        except ValueError as error:
            print(error)
            continue
        if getpass.getpass("Repite la contraseña: ") == password:
            break
        print("No coinciden.")
    secret = security.new_totp_secret()
    plain, records = security.new_recovery_codes()
    store.write({"user": name, "password": record, "totp": {"secret": secret, "last_counter": 0}, "recovery": records})
    print("\nSecreto TOTP (escríbelo en tu aplicación de autenticación):\n%s" % secret)
    print("\nEnlace otpauth:\n%s" % security.otpauth_uri(secret, name))
    print("\nCódigos de recuperación, de un solo uso. Guárdalos ahora; no se vuelven a mostrar:")
    for code in plain:
        print("  " + code)
    return 0


def run(root):
    store = state.AdminStore(root)
    if not store.read():
        print("Falta el administrador. Ejecuta primero: python -m webpanel setup")
        return 1
    host, port, cert, key = config(root)
    if not (cert.exists() and key.exists()):
        state.make_self_signed(cert, key)
        print("Creado certificado autofirmado en %s" % cert)
    server = serve(Panel(root), host, port, cert, key)
    logging.getLogger(__name__).info("Panel en https://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    root = state.state_root()
    os.environ.setdefault("SRB_STATE_DIR", str(root))
    command = argv[0] if argv else "run"
    try:
        if command == "setup":
            return setup(root)
        if command == "reset-password":
            return setup(root, True)
        if command == "run":
            return run(root)
        if command == "block" and len(argv) == 2:
            print("Bloqueada:", remote_ip_block.add(argv[1], "manual: línea de comandos", None, root))
            return 0
        if command == "unblock" and len(argv) == 2:
            remote_ip_block.remove(argv[1], root)
            return 0
        if command == "blocked":
            for item in remote_ip_block.entries(root):
                print(item["ip"], item.get("reason", ""))
            return 0
    except ValueError as error:
        print(error)
        return 2
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
