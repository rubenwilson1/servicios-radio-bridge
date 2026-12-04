# Servicios Radio Bridge en Linux (VPS, sin interfaz gráfica)

El puente es un relé: las emisoras se conectan hacia fuera al servidor (sirve con CGNAT, sin abrir puertos en casa).
Solo hay que abrir en el servidor el puerto del puente (8766 por defecto) y, si activas la distribución, su puerto.

## Instalar
    git clone <repositorio> && cd <carpeta>
    sudo bash deploy/instalar.sh

Requisitos: Ubuntu/Debian con systemd, python3 (3.9 o superior), openssl. No hace falta PySide6, audio ni pywin32.
El script: crea el usuario sin privilegios srbridge, copia el código a /opt/serviciosradiobridge, datos en
/var/lib/serviciosradiobridge (permisos 700), crea config.json y un certificado autofirmado, instala y arranca los servicios
serviciosradiobridge y serviciosradiopanel (Restart=always, arrancan al reiniciar), y pide crear el administrador del panel.
Puedes repetirlo para actualizar: no borra datos, config ni certificados. No toca el cortafuegos.
Variable opcional SRB_HOSTNAME=midominio.com para el nombre del certificado autofirmado.

## Comandos útiles
    systemctl status serviciosradiobridge serviciosradiopanel
    journalctl -u serviciosradiobridge -f
    tail /var/lib/serviciosradiobridge/error.log
    cd /opt/serviciosradiobridge && sudo -u srbridge env SRB_STATE_DIR=/var/lib/serviciosradiobridge python3 -m webpanel blocked

## Configuración
/var/lib/serviciosradiobridge/config.json: {"host": "0.0.0.0", "port": 8766}. Reinicia con `systemctl restart serviciosradiobridge`.
Certificado real: sustituye remote-cert.pem y remote-key.pem (propietario srbridge, clave 600).
Puertos por debajo de 1024 (por ejemplo 443): añade AmbientCapabilities=CAP_NET_BIND_SERVICE a la unidad.

## Panel
Ver README-panel.md: acceso por túnel SSH, exposición opcional, 2FA, IP bloqueadas y usuarios.

## Estado de pruebas
Probado: arranque, TLS, parada limpia y script de instalación en modo de prueba (sin systemd) en Ubuntu 22.04.
No probado: instalación real con systemd en un VPS, audio real con emisores, NVDA.
