"""HTML accesible (lector de pantalla): sin JavaScript, sin recarga automática, etiquetas reales."""
import datetime
from html import escape as e

STYLE = ("body{font-family:sans-serif;max-width:60em;margin:1em auto;padding:0 1em;line-height:1.5}"
         "a:focus,button:focus,input:focus,select:focus{outline:3px solid #005fcc;outline-offset:2px}"
         "table{border-collapse:collapse}th,td{border:1px solid #666;padding:.3em .6em;text-align:left}"
         ".skip{position:absolute;left:-999px}.skip:focus{left:0}"
         "[role=alert]{border:2px solid #b00020;padding:.5em}[role=status]{border:2px solid #176b2c;padding:.5em}")

NAV = (("/", "Resumen"), ("/connections", "Emisores conectados"), ("/users", "Usuarios"),
       ("/service", "Servicio"), ("/blocked", "IP bloqueadas"), ("/certificate", "Certificado"), ("/security", "Seguridad"))

MESSAGES = {
    "created": "Usuario creado.", "updated": "Cambios guardados.", "deleted": "Usuario eliminado.",
    "disconnect": "Desconexión solicitada. El servicio la aplica en unos segundos.",
    "service": "Orden enviada al servicio.", "password": "Contraseña cambiada. Vuelve a iniciar sesión.",
    "codes": "Códigos de recuperación nuevos generados.", "blocked": "IP bloqueada.",
    "unblocked": "IP desbloqueada.",
}


def layout(title, body, nonce, current=None, user=None, csrf=None):
    nav = ""
    if user:
        items = []
        for href, label in NAV:
            mark = ' aria-current="page"' if href == current else ""
            items.append('<li><a href="%s"%s>%s</a></li>' % (href, mark, e(label)))
        nav = ('<nav aria-label="Principal"><ul>%s</ul>'
               '<form method="post" action="/logout"><input type="hidden" name="csrf" value="%s">'
               '<button type="submit">Cerrar sesión</button></form></nav>' % ("".join(items), e(csrf or "")))
    return ('<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>%s - Servicios Radio Bridge</title><style nonce="%s">%s</style></head><body>'
            '<a class="skip" href="#contenido">Saltar al contenido</a><header><p>Servicios Radio Bridge</p></header>'
            '%s<main id="contenido"><h1>%s</h1>%s</main></body></html>'
            % (e(title), nonce, STYLE, nav, e(title), body))


def alert(text):
    return '<p role="alert" id="error">%s</p>' % e(text) if text else ""


def status(text):
    return '<p role="status">%s</p>' % e(text) if text else ""


def hidden(csrf):
    return '<input type="hidden" name="csrf" value="%s">' % e(csrf)


def login_page(nonce, error=""):
    body = (alert(error) +
            '<form method="post" action="/login"><p><label for="user">Usuario</label><br>'
            '<input id="user" name="user" type="text" autocomplete="username" required autofocus></p>'
            '<p><label for="password">Contraseña</label><br>'
            '<input id="password" name="password" type="password" autocomplete="current-password" required></p>'
            '<p><button type="submit">Continuar</button></p></form>')
    return layout("Iniciar sesión", body, nonce)


def totp_page(nonce, csrf, error=""):
    body = (alert(error) +
            '<form method="post" action="/login/2fa">%s<p><label for="code">Código de la aplicación de '
            'autenticación (6 dígitos) o código de recuperación</label><br>'
            '<input id="code" name="code" type="text" inputmode="text" autocomplete="one-time-code" '
            'required autofocus></p><p><button type="submit">Entrar</button></p></form>' % hidden(csrf))
    return layout("Segundo factor", body, nonce)


def fmt_time(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024


def dashboard(nonce, user, csrf, service, conns, users, flash, certs):
    count = "no disponible (servicio parado o sin datos)" if conns is None else str(len(conns["connections"]))
    soon = [name for name, info in certs if info and (info.get("expired") or info.get("expires_within_30_days"))]
    warn = alert("Revisa el certificado: %s caduca pronto o ya caducó." % ", ".join(soon)) if soon else ""
    body = (status(MESSAGES.get(flash, "")) + warn +
            '<h2>Estado</h2><ul><li>Servicio: %s</li><li>Conexiones emparejadas ahora: %s</li>'
            '<li>Usuarios de emisores: %d</li></ul>' % (e(service), e(count), users))
    return layout("Resumen", body, nonce, "/", user, csrf)


def connections_page(nonce, user, csrf, data, flash):
    if data is None:
        content = "<p>No hay datos del servicio. Comprueba que está en ejecución.</p>"
    else:
        rows = []
        for item in data["connections"]:
            ident = str(item.get("id", ""))
            started = fmt_time(item["started"]) if isinstance(item.get("started"), (int, float)) else "?"
            rows.append(
                '<tr><th scope="row">%s</th><td>%s</td><td>%s</td><td>%s</td><td>'
                '<form method="post" action="/connections/disconnect">%s<input type="hidden" name="id" value="%s">'
                '<button type="submit" aria-label="Desconectar la conexión %s">Desconectar</button></form></td></tr>'
                % (e(ident[:8]), e(started), e(fmt_bytes(item.get("sent_bytes"))),
                   e(fmt_bytes(item.get("received_bytes"))), hidden(csrf), e(ident), e(ident[:8])))
        table = ('<table><caption>Conexiones emparejadas</caption><thead><tr><th scope="col">Identificador</th>'
                 '<th scope="col">Inicio</th><th scope="col">Enviado</th><th scope="col">Recibido</th>'
                 '<th scope="col">Acción</th></tr></thead><tbody>%s</tbody></table>' % "".join(rows)
                 if rows else "<p>No hay conexiones emparejadas.</p>")
        content = ('<p>Pendientes de emparejar: %d. Tráfico total: %s. Dato de hace %d segundos.</p>%s'
                   % (int(data["pending"]), e(fmt_bytes(data["total_bytes"])), int(data["age"]), table))
    body = status(MESSAGES.get(flash, "")) + content + '<p><a href="/connections">Actualizar</a></p>'
    return layout("Emisores conectados", body, nonce, "/connections", user, csrf)


def users_page(nonce, user, csrf, users, flash, error=""):
    rows = []
    for name in sorted(users):
        info = users[name]
        q = name
        rows.append(
            '<tr><th scope="row">%s</th><td>%s</td><td>%s</td><td>'
            '<form method="post" action="/users/update">%s<input type="hidden" name="name" value="%s">'
            '<label for="a-%s" class="skip">Acción para %s</label>'
            '<select id="a-%s" name="action"><option value="toggle">%s</option>'
            '<option value="distribution">%s distribución</option></select> '
            '<button type="submit">Aplicar a %s</button></form> '
            '<a href="/users/delete?name=%s">Eliminar %s</a></td></tr>'
            % (e(name), "Activo" if info.get("enabled") else "Desactivado",
               "Sí" if info.get("distribution") else "No", hidden(csrf), e(q), e(q), e(q), e(q),
               "Desactivar" if info.get("enabled") else "Activar",
               "Quitar" if info.get("distribution") else "Permitir", e(q), e(q), e(q)))
    table = ('<table><caption>Usuarios de emisores</caption><thead><tr><th scope="col">Nombre</th>'
             '<th scope="col">Estado</th><th scope="col">Distribución</th><th scope="col">Acciones</th></tr>'
             '</thead><tbody>%s</tbody></table>' % "".join(rows)) if rows else "<p>No hay usuarios.</p>"
    form = ('<h2>Crear o cambiar contraseña de un usuario</h2><form method="post" action="/users/create">%s'
            '<p><label for="nname">Nombre de usuario</label><br><input id="nname" name="name" type="text" '
            'required maxlength="128"></p><p><label for="npass">Contraseña (mínimo 10 caracteres)</label><br>'
            '<input id="npass" name="password" type="password" autocomplete="new-password" required></p>'
            '<p><button type="submit">Guardar usuario</button></p></form>' % hidden(csrf))
    return layout("Usuarios", status(MESSAGES.get(flash, "")) + alert(error) + table + form, nonce,
                  "/users", user, csrf)


def delete_page(nonce, user, csrf, name):
    body = ('<p>¿Eliminar al usuario %s? No se puede deshacer.</p><form method="post" action="/users/delete">%s'
            '<input type="hidden" name="name" value="%s"><p><button type="submit">Sí, eliminar</button> '
            '<a href="/users">Cancelar</a></p></form>' % (e(name), hidden(csrf), e(name)))
    return layout("Eliminar usuario", body, nonce, "/users", user, csrf)


def service_page(nonce, user, csrf, state, flash, error=""):
    buttons = "".join('<form method="post" action="/service">%s<input type="hidden" name="action" value="%s">'
                      '<button type="submit">%s</button></form>' % (hidden(csrf), a, label)
                      for a, label in (("start", "Iniciar"), ("stop", "Detener"), ("restart", "Reiniciar")))
    body = (status(MESSAGES.get(flash, "")) + alert(error) +
            "<p>Estado actual: %s</p><h2>Acciones</h2>%s" % (e(state), buttons))
    return layout("Servicio", body, nonce, "/service", user, csrf)


def certificate_page(nonce, user, csrf, certs):
    sections = []
    for label, path, info in certs:
        if info is None:
            sections.append("<h2>%s</h2><p>No encontrado o ilegible: %s</p>" % (e(label), e(str(path))))
            continue
        flag = "CADUCADO" if info.get("expired") else ("caduca en menos de 30 días" if info.get("expires_within_30_days") else "vigente")
        sections.append("<h2>%s</h2><ul><li>Archivo: %s</li><li>Sujeto: %s</li><li>Válido hasta: %s</li>"
                        "<li>Estado: %s</li><li>Huella SHA-256: %s</li></ul>"
                        % (e(label), e(str(path)), e(info.get("subject", "?")), e(info.get("not_after", "?")),
                           e(flag), e(info.get("fingerprint", "?"))))
    note = ("<p>El panel solo muestra el estado. Para renovar, sustituye los archivos del certificado y reinicia "
            "el servicio (ver la documentación). Con el puerto 80 ocupado usa validación DNS-01.</p>")
    return layout("Certificado", "".join(sections) + note, nonce, "/certificate", user, csrf)


def security_page(nonce, user, csrf, remaining, flash, error="", new_codes=None):
    codes = ""
    if new_codes:
        items = "".join("<li>%s</li>" % e(c) for c in new_codes)
        codes = ('<h2>Códigos de recuperación nuevos</h2><p>Guárdalos ahora. No se volverán a mostrar. '
                 'Cada uno vale una sola vez.</p><ol>%s</ol>' % items)
    body = (status(MESSAGES.get(flash, "")) + alert(error) + codes +
            "<p>Códigos de recuperación sin usar: %d.</p>" % remaining +
            '<h2>Cambiar contraseña</h2><form method="post" action="/security/password">%s'
            '<p><label for="cur">Contraseña actual</label><br><input id="cur" name="current" type="password" '
            'autocomplete="current-password" required></p><p><label for="new">Contraseña nueva (mínimo 12 caracteres)'
            '</label><br><input id="new" name="new" type="password" autocomplete="new-password" required></p>'
            '<p><button type="submit">Cambiar contraseña</button></p></form>'
            '<h2>Generar códigos de recuperación nuevos</h2><form method="post" action="/security/codes">%s'
            '<p><label for="tc">Código actual de la aplicación de autenticación</label><br>'
            '<input id="tc" name="code" type="text" autocomplete="one-time-code" required></p>'
            '<p><button type="submit">Generar códigos</button></p></form>' % (hidden(csrf), hidden(csrf)))
    return layout("Seguridad", body, nonce, "/security", user, csrf)


def error_page(nonce, title, text):
    return layout(title, "<p>%s</p>" % e(text), nonce)


def blocked_page(nonce, user, csrf, entries, flash, error=""):
    rows = []
    for item in sorted(entries, key=lambda x: -x.get("since", 0)):
        until = fmt_time(item["until"]) if item.get("until") else "Sin caducidad"
        rows.append('<tr><th scope="row">%s</th><td>%s</td><td>%s</td><td>%s</td><td>'
                    '<form method="post" action="/blocked/remove">%s<input type="hidden" name="ip" value="%s">'
                    '<button type="submit" aria-label="Desbloquear %s">Desbloquear</button></form></td></tr>'
                    % (e(item["ip"]), e(item.get("reason", "")), e(fmt_time(item["since"])) if item.get("since") else "?",
                       e(until), hidden(csrf), e(item["ip"]), e(item["ip"])))
    table = ('<table><caption>Direcciones bloqueadas</caption><thead><tr><th scope="col">Dirección</th>'
             '<th scope="col">Motivo</th><th scope="col">Desde</th><th scope="col">Hasta</th>'
             '<th scope="col">Acción</th></tr></thead><tbody>%s</tbody></table>' % "".join(rows)
             if rows else "<p>No hay direcciones bloqueadas.</p>")
    form = ('<h2>Bloquear una dirección</h2><p>Se aplica al panel, al puente de audio y a la distribución.</p>'
            '<form method="post" action="/blocked/add">%s<p><label for="ip">Dirección IP o red (por ejemplo 203.0.113.5 '
            'o 203.0.113.0/24)</label><br><input id="ip" name="ip" type="text" required></p>'
            '<p><label for="dur">Duración</label><br><select id="dur" name="duration"><option value="1h">1 hora</option>'
            '<option value="24h" selected>24 horas</option><option value="7d">7 días</option>'
            '<option value="forever">Sin caducidad</option></select></p>'
            '<p><label for="why">Motivo (opcional)</label><br><input id="why" name="reason" type="text" maxlength="60"></p>'
            '<p><button type="submit">Bloquear</button></p></form>' % hidden(csrf))
    note = "<p>Además, el sistema bloquea solo 24 horas a una IP tras 10 intentos fallidos en 10 minutos.</p>"
    return layout("IP bloqueadas", status(MESSAGES.get(flash, "")) + alert(error) + table + form + note,
                  nonce, "/blocked", user, csrf)
