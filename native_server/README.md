# Servidor nativo (C++) de Servicios Radio Bridge

Puente TLS de emparejamiento, distribución HTTP y panel web en un solo binario,
sin Python. Reemplaza a `remote_bridge_linux.py` y a `webpanel` con los mismos
protocolos, los mismos archivos de estado y los mismos nombres de servicio,
así que una instalación existente migra sin tocar su directorio de datos.

## Compilar

```sh
sudo apt-get install -y build-essential cmake libssl-dev   # Debian/Ubuntu
cd native_server
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j
```

El binario queda en `native_server/build/srbbridge`.

## Probar

```sh
python3 tests_native.py build/srbbridge
```

Cinco pruebas de integración: emparejamiento TLS del puente, autenticación
fallida, IP bloqueada, túnel de distribución con audiencia e ICY, y panel
completo (login + TOTP + usuarios + bloqueo de IP).

## Instalar en un VPS

```sh
sudo bash deploy/instalar-nativo.sh
```

Instala el binario en `/opt/serviciosradiobridge`, crea los servicios
`serviciosradiobridge` y `serviciosradiopanel` (mismos nombres que la versión
Python), el sudoers para reiniciar el puente desde el panel, y guía la creación
del administrador del panel (secreto TOTP + códigos de recuperación).

## Uso del binario

```
srbbridge service           puente y distribución (systemd: serviciosradiobridge)
srbbridge panel             panel web (systemd: serviciosradiopanel)
srbbridge setup             crea el administrador del panel
srbbridge reset-password    cambia contraseña, TOTP y códigos
srbbridge block IP|red      bloquea una IP o red (CIDR)
srbbridge unblock IP|red    la desbloquea
srbbridge blocked           lista las bloqueadas
```

Estado en `SRB_STATE_DIR` (por defecto `/var/lib/serviciosradiobridge`):
`config.json`, `clients.json`, `panel-admin.json`, `panel-config.json`,
`blocked-ips.json`, `status.json`, certificados. Los formatos son idénticos a
los de la versión Python.
