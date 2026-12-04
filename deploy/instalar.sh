#!/usr/bin/env bash
# Instalador del puente y del panel en un VPS Linux. Ejecutar como root desde la carpeta del código:
#   sudo bash deploy/instalar.sh
# No abre puertos ni toca el cortafuegos. Se puede repetir sin perder datos.
# Variables: SRB_PREFIX (código, por defecto /opt/serviciosradiobridge), SRB_STATE_DIR (datos, por defecto
# /var/lib/serviciosradiobridge), SRB_NO_SYSTEMD=1 (no instala servicios; para pruebas).
set -euo pipefail
PREFIX="${SRB_PREFIX:-/opt/serviciosradiobridge}"
STATE="${SRB_STATE_DIR:-/var/lib/serviciosradiobridge}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME=srbridge
NO_SYSTEMD="${SRB_NO_SYSTEMD:-0}"

if [ "$NO_SYSTEMD" != 1 ] && [ "$(id -u)" -ne 0 ]; then echo "Ejecuta como root: sudo bash deploy/instalar.sh"; exit 1; fi
command -v python3 >/dev/null || { echo "Falta python3"; exit 1; }
command -v openssl >/dev/null || { echo "Falta openssl"; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Hace falta Python 3.9 o superior"; exit 1; }

FILES="native_mixer.py remote_bridge.py remote_bridge_credentials.py remote_bridge_http_acme.py remote_bridge_http_audience.py
remote_bridge_http_certwatch.py remote_bridge_http_frames.py remote_bridge_http_listener.py remote_bridge_http_protocol.py
remote_bridge_http_service.py remote_bridge_http_sessions.py remote_bridge_http_tls.py remote_bridge_http_tunnel.py
remote_bridge_linux.py remote_bridge_native.py remote_bridge_service.py remote_ip_block.py distribution_secrets.py LICENSE.txt"

if [ "$NO_SYSTEMD" != 1 ]; then
  id "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$STATE" --shell /usr/sbin/nologin "$USER_NAME"
fi
mkdir -p "$PREFIX" "$STATE"
for f in $FILES; do install -m 644 "$SRC/$f" "$PREFIX/$f"; done
rm -rf "$PREFIX/webpanel"; cp -r "$SRC/webpanel" "$PREFIX/webpanel"; find "$PREFIX/webpanel" -name __pycache__ -prune -exec rm -rf {} +
[ -f "$SRC/native_audio/build/libsrb_audio.so" ] && install -m 755 "$SRC/native_audio/build/libsrb_audio.so" "$PREFIX/libsrb_audio.so" || true
chmod 700 "$STATE"

if [ ! -f "$STATE/config.json" ]; then
  printf '{\n  "host": "0.0.0.0",\n  "port": 8766\n}\n' > "$STATE/config.json"
fi
if [ ! -f "$STATE/remote-cert.pem" ] || [ ! -f "$STATE/remote-key.pem" ]; then
  HOST="${SRB_HOSTNAME:-localhost}"
  ( umask 077; openssl req -x509 -newkey rsa:3072 -nodes -keyout "$STATE/remote-key.pem" -out "$STATE/remote-cert.pem" \
      -days 825 -subj "/CN=$HOST" -addext "subjectAltName=DNS:$HOST,DNS:localhost,IP:127.0.0.1" 2>/dev/null )
  echo "Creado certificado autofirmado del puente (CN=$HOST). Cámbialo por uno real cuando tengas dominio."
fi
[ "$NO_SYSTEMD" != 1 ] && chown -R "$USER_NAME:$USER_NAME" "$STATE" "$PREFIX" || true

if [ "$NO_SYSTEMD" != 1 ]; then
  for unit in serviciosradiobridge serviciosradiopanel; do
    sed "s#/opt/serviciosradiobridge#$PREFIX#g; s#/var/lib/serviciosradiobridge#$STATE#g" "$SRC/deploy/$unit.service" > "/etc/systemd/system/$unit.service"
  done
  SYSTEMCTL="$(command -v systemctl)"
  printf '%s ALL=(root) NOPASSWD: %s restart serviciosradiobridge, %s start serviciosradiobridge, %s stop serviciosradiobridge\n' \
    "$USER_NAME" "$SYSTEMCTL" "$SYSTEMCTL" "$SYSTEMCTL" > /tmp/srbridge.sudoers
  visudo -cf /tmp/srbridge.sudoers >/dev/null && install -m 440 /tmp/srbridge.sudoers /etc/sudoers.d/srbridge
  rm -f /tmp/srbridge.sudoers
  systemctl daemon-reload
  systemctl enable --now serviciosradiobridge
  echo "Puente instalado y en marcha (puerto 8766)."
fi

if [ ! -f "$STATE/panel-admin.json" ]; then
  echo
  echo "Ahora crea el administrador del panel (te dará el secreto TOTP y los códigos de recuperación):"
  if [ "$NO_SYSTEMD" != 1 ]; then
    ( cd "$PREFIX" && sudo -u "$USER_NAME" env SRB_STATE_DIR="$STATE" python3 -m webpanel setup )
  else
    ( cd "$PREFIX" && SRB_STATE_DIR="$STATE" python3 -m webpanel setup )
  fi
fi
if [ "$NO_SYSTEMD" != 1 ]; then
  systemctl enable --now serviciosradiopanel
  echo "Panel en https://127.0.0.1:2000 (solo local). Desde tu PC: ssh -L 2000:127.0.0.1:2000 usuario@servidor"
fi
