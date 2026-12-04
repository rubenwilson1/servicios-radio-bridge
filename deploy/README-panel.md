# Panel web del Bridge (Linux, sin interfaz gráfica)

Estado: escrito y probado solo con pruebas automáticas locales (Python 3.10, HTTPS real en 127.0.0.1).
No probado en un VPS, ni con NVDA, ni con systemd real. El servicio del puente en Linux aún no existe (fase de portado).

## Instalación (resumen)
    sudo useradd --system --home /var/lib/serviciosradiobridge --shell /usr/sbin/nologin srbridge
    sudo install -d -o srbridge -g srbridge -m 700 /var/lib/serviciosradiobridge
    # copiar el código a /opt/serviciosradiobridge
    sudo -u srbridge env SRB_STATE_DIR=/var/lib/serviciosradiobridge python3 -m webpanel setup
    sudo cp deploy/serviciosradiopanel.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now serviciosradiopanel

`setup` pide usuario y contraseña (mínimo 12), muestra el secreto TOTP y 8 códigos de recuperación una sola vez.

## Dirección y puerto
Por defecto 127.0.0.1:2000. Desde tu PC, por SSH: `ssh -L 2000:127.0.0.1:2000 usuario@vps` y abre https://127.0.0.1:2000.
Para exponerlo, crea `/var/lib/serviciosradiobridge/panel-config.json`:
    {"host": "0.0.0.0", "port": 2000, "certificate": "/ruta/cert.pem", "key": "/ruta/clave.pem"}
o usa SRB_PANEL_HOST / SRB_PANEL_PORT. HTTPS y 2FA son siempre obligatorios; sin certificado se crea uno autofirmado
(el navegador avisará). Con un certificado de una autoridad (DNS-01) no hay aviso. Abre el puerto 2000 solo si hace falta.

## IP bloqueadas
Archivo blocked-ips.json. Panel > IP bloqueadas (manual, con duración) o por línea de comandos:
`python -m webpanel block 203.0.113.5`, `unblock`, `blocked`.
Automático: 10 fallos de acceso en 10 minutos bloquean 24 horas (panel, puente de audio y túnel de distribución).
El panel además limita a 5 fallos y espera 60/300/900 s. Las IP locales no se bloquean automáticamente.
Aplicación: al aceptar la conexión en el panel y en el oyente de distribución, y al iniciar sesión en el puente de audio.
Un bloqueo no corta conexiones ya abiertas. No usa cortafuegos del sistema.

## Nota de diseño (futuro, no implementado)
Las cuentas viven en clients.json, un diccionario por usuario. Hoy cada cuenta tiene el campo "enabled"
(activa/suspendida) y el panel lo cambia; ese es el estado. Campos previstos, que se pueden añadir sin romper lo existente:
- "expires": fecha de vencimiento (UTC). Pasada la fecha, la cuenta cuenta como suspendida.
- "programs": programas permitidos (Broadcaster, Editor...).
Validación futura: cada programa pide al servidor "¿cuenta activa?" tras iniciar sesión y la repite cada cierto tiempo.
Suspender desde el panel inhabilita el programa en ese equipo en la siguiente validación.
Periodo de gracia offline (a decidir con Rubén): si el servidor no responde, el programa sigue funcionando hasta N días
desde la última validación correcta (propuesta: 7), con un aviso accesible; pasado ese plazo se inhabilita.
La respuesta de validación debería ir firmada para que no se pueda falsificar un "activa" en el equipo.
Permisos por cuenta (futuro): cada cuenta tendría un conjunto de funciones activadas ("features", por ejemplo
{"emitir": true, "editor": false, "distribucion": true}), o un "plan" que las agrupe. El servidor las devuelve junto
con el estado en la validación firmada, y cada programa activa o desactiva sus funciones según esa respuesta.
El panel mostraría y cambiaría estos permisos por usuario. Los campos nuevos son opcionales: una cuenta sin "features"
mantiene el comportamiento actual. Sin implementar.
