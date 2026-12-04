"""Provision the standalone bridge from an elevated installer."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
from remote_identity import ensure_identity

ROOT = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "ServiciosRadioBridge"
SERVICE = "ServiciosRadioBridge"

def run(*args):
    subprocess.run(list(args), check=True)

def provision(service_exe, port=8766):
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError("Se requieren permisos de administrador")
    if not 1 <= port <= 65535:
        raise ValueError("Puerto inválido")
    exe = Path(service_exe).resolve(strict=True)
    ROOT.mkdir(parents=True, exist_ok=True)
    # Restrict credentials to SYSTEM and local administrators.
    run("icacls", str(ROOT), "/inheritance:r", "/grant:r",
        "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F")
    ensure_identity(ROOT)
    config_path = ROOT / "config.json"
    if not config_path.exists():
        config_path.write_text(json.dumps({"host": "0.0.0.0", "port": port}, indent=2), encoding="utf-8")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    port = int(config.get("port", 8766))
    if not 1 <= port <= 65535:
        raise ValueError("Puerto configurado inválido")
    exists = subprocess.run(["sc.exe", "query", SERVICE], capture_output=True).returncode == 0
    run("sc.exe", "config" if exists else "create", SERVICE,
        "binPath=", f'"{exe}"', "start=", "auto",
        "DisplayName=", "Servicios Radio Bridge")
    run("sc.exe", "description", SERVICE, "Transporte cifrado de audio remoto")
    run("sc.exe", "failure", SERVICE, "reset=", "86400",
        "actions=", "restart/5000/restart/15000/restart/60000")
    run("sc.exe", "failureflag", SERVICE, "1")
    subprocess.run(["netsh", "advfirewall", "firewall", "delete", "rule",
                    "name=Servicios Radio Bridge"], capture_output=True)
    run("netsh", "advfirewall", "firewall", "add", "rule",
        "name=Servicios Radio Bridge", "dir=in", "action=allow",
        "protocol=TCP", f"localport={port}", f"program={exe}")
    import win32serviceutil
    import win32service
    if win32serviceutil.QueryServiceStatus(SERVICE)[1] != win32service.SERVICE_RUNNING:
        win32serviceutil.StartService(SERVICE)
        win32serviceutil.WaitForServiceStatus(SERVICE, win32service.SERVICE_RUNNING, 30)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("service_exe")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    provision(args.service_exe, args.port)
