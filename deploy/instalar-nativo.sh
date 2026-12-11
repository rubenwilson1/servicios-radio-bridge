#!/usr/bin/env bash
# Instalador del puente NATIVO (C++, sin Python) y del panel en un VPS Linux.
# Ejecutar como root desde la carpeta del código, tras compilar native_server:
#   sudo bash deploy/instalar-nativo.sh
# Usa los mismos nombres de servicio y el mismo directorio de estado que la
# versión Python, así que se puede migrar sin perder datos ni cambiar el panel.
# No abre puertos ni toca el cortafuegos. Se puede repetir sin perder datos.
# Variables: SRB_PREFIX (código, por defecto /opt/serviciosradiobridge), SRB_STATE_DIR (datos, por defecto
# /var/lib/serviciosradiobridge), SRB_NO_SYSTEMD=1 (no instala servicios; para pruebas),
# SRB_BIN (ruta del binario srbbridge; por defecto native_server/build/srbbridge).
set -euo pipefail
PREFIX="${SRB_PREFIX:-/opt/serviciosradiobridge}"
STATE="${SRB_STATE_DIR:-/var/lib/serviciosradiobridge}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${SRB_BIN:-$SRC/native_server/build/srbbridge}"
USER_NAME=srbridge
NO_SYSTEMD="${SRB_NO_SYSTEMD:-0}"

if [ "$NO_SYSTEMD" != 1 ] && [ "$(id -u)" -ne 0 ]; then echo "Ejecuta como root: sudo bash deploy/instalar-nativo.sh"; exit 1; fi
[ -x "$BIN" ] || { echo "Falta el binario: $BIN (compila native_server antes; ver native_server/README.md)"; exit 1; }

if [ "$NO_SYSTEMD" != 1 ]; then
  id "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$STATE" --shell /usr/sbin/nologin "$USER_NAME"
fi
if [ "$NO_SYSTEMD" != 1 ]; then
  install -d -m 755 -o root -g root "$PREFIX"
else
  mkdir -p "$PREFIX"
fi
mkdir -p "$STATE"
BIN_TMP="$(mktemp "$PREFIX/.srbbridge.XXXXXX")"
trap 'rm -f -- "$BIN_TMP"' EXIT
install -m 755 "$BIN" "$BIN_TMP"
mv -fT -- "$BIN_TMP" "$PREFIX/srbbridge"
trap - EXIT
chmod 700 "$STATE"

if [ ! -f "$STATE/config.json" ]; then
  printf '{\n  "host": "0.0.0.0",\n  "port": 8766\n}\n' > "$STATE/config.json"
fi
if [ "$NO_SYSTEMD" != 1 ]; then
  chown -Rh "$USER_NAME:$USER_NAME" "$STATE"
  for unit in serviciosradiobridge serviciosradiopanel; do
    sed "s#/opt/serviciosradiobridge#$PREFIX#g; s#/var/lib/serviciosradiobridge#$STATE#g" "$SRC/deploy/$unit.native.service" > "/etc/systemd/system/$unit.service"
  done
  SYSTEMCTL="$(command -v systemctl)"
  SUDOERS_TMP="$(mktemp)"
  trap 'rm -f -- "$SUDOERS_TMP"' EXIT
  printf '%s ALL=(root) NOPASSWD: %s restart serviciosradiobridge, %s start serviciosradiobridge, %s stop serviciosradiobridge\n' \
    "$USER_NAME" "$SYSTEMCTL" "$SYSTEMCTL" "$SYSTEMCTL" > "$SUDOERS_TMP"
  visudo -cf "$SUDOERS_TMP"
  install -m 440 "$SUDOERS_TMP" /etc/sudoers.d/srbridge
  rm -f -- "$SUDOERS_TMP"
  trap - EXIT
fi

if [ ! -f "$STATE/panel-admin.json" ]; then
  echo
  echo "Ahora crea el administrador del panel (te dará el secreto TOTP y los códigos de recuperación):"
  if [ "$NO_SYSTEMD" != 1 ]; then
    sudo -u "$USER_NAME" env SRB_STATE_DIR="$STATE" "$PREFIX/srbbridge" setup
  else
    SRB_STATE_DIR="$STATE" "$PREFIX/srbbridge" setup
  fi
fi
if [ "$NO_SYSTEMD" != 1 ]; then
  systemctl daemon-reload
  systemctl enable serviciosradiobridge serviciosradiopanel
  systemctl restart serviciosradiobridge serviciosradiopanel
  systemctl is-active serviciosradiobridge serviciosradiopanel
  echo "Panel en https://127.0.0.1:2000 (solo local). Desde tu PC: ssh -L 2000:127.0.0.1:2000 usuario@servidor"
fi
