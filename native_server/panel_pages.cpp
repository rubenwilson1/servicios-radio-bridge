// Port de webpanel/pages.py: HTML accesible, sin JavaScript.
#include "panel_pages.hpp"

#include <algorithm>
#include <cstdio>
#include <ctime>

namespace srb::pages {
namespace {

const char* kStyle =
    "body{font-family:sans-serif;max-width:60em;margin:1em auto;padding:0 1em;line-height:1.5}"
    "a:focus,button:focus,input:focus,select:focus{outline:3px solid #005fcc;outline-offset:2px}"
    "table{border-collapse:collapse}th,td{border:1px solid #666;padding:.3em .6em;text-align:left}"
    ".skip{position:absolute;left:-999px}.skip:focus{left:0}"
    "[role=alert]{border:2px solid #b00020;padding:.5em}[role=status]{border:2px solid #176b2c;padding:.5em}";

const std::pair<const char*, const char*> kNav[] = {
    {"/", "Resumen"},
    {"/connections", "Emisores conectados"},
    {"/users", "Usuarios"},
    {"/service", "Servicio"},
    {"/blocked", "IP bloqueadas"},
    {"/certificate", "Certificado"},
    {"/security", "Seguridad"},
};

std::string esc(const std::string& text) {
    std::string out;
    out.reserve(text.size());
    for (char ch : text) {
        switch (ch) {
            case '&': out += "&amp;"; break;
            case '<': out += "&lt;"; break;
            case '>': out += "&gt;"; break;
            case '"': out += "&quot;"; break;
            case '\'': out += "&#x27;"; break;
            default: out += ch;
        }
    }
    return out;
}

std::string message_for(const std::string& flash) {
    static const std::pair<const char*, const char*> messages[] = {
        {"created", "Usuario creado."},
        {"updated", "Cambios guardados."},
        {"deleted", "Usuario eliminado."},
        {"disconnect", "Desconexión solicitada. El servicio la aplica en unos segundos."},
        {"service", "Orden enviada al servicio."},
        {"password", "Contraseña cambiada. Vuelve a iniciar sesión."},
        {"codes", "Códigos de recuperación nuevos generados."},
        {"blocked", "IP bloqueada."},
        {"unblocked", "IP desbloqueada."},
    };
    for (const auto& item : messages)
        if (flash == item.first) return item.second;
    return "";
}

std::string layout(const std::string& title, const std::string& body, const std::string& nonce,
                   const std::string& current = "", const std::string& user = "",
                   const std::string& csrf = "") {
    std::string nav;
    if (!user.empty()) {
        std::string items;
        for (const auto& entry : kNav) {
            items += "<li><a href=\"";
            items += entry.first;
            items += "\"";
            if (current == entry.first) items += " aria-current=\"page\"";
            items += ">" + esc(entry.second) + "</a></li>";
        }
        nav = "<nav aria-label=\"Principal\"><ul>" + items + "</ul>"
              "<form method=\"post\" action=\"/logout\"><input type=\"hidden\" name=\"csrf\" value=\"" +
              esc(csrf) + "\"><button type=\"submit\">Cerrar sesión</button></form></nav>";
    }
    return "<!DOCTYPE html><html lang=\"es\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
           "<title>" + esc(title) + " - Servicios Radio Bridge</title><style nonce=\"" + nonce + "\">" +
           kStyle + "</style></head><body>"
           "<a class=\"skip\" href=\"#contenido\">Saltar al contenido</a><header><p>Servicios Radio Bridge</p></header>" +
           nav + "<main id=\"contenido\"><h1>" + esc(title) + "</h1>" + body + "</main></body></html>";
}

std::string alert(const std::string& text) {
    return text.empty() ? "" : "<p role=\"alert\" id=\"error\">" + esc(text) + "</p>";
}

std::string status(const std::string& text) {
    return text.empty() ? "" : "<p role=\"status\">" + esc(text) + "</p>";
}

std::string hidden(const std::string& csrf) {
    return "<input type=\"hidden\" name=\"csrf\" value=\"" + esc(csrf) + "\">";
}

std::string fmt_time(double ts) {
    const std::time_t when = static_cast<std::time_t>(ts);
    std::tm tm {};
    gmtime_r(&when, &tm);
    char buffer[32];
    std::strftime(buffer, sizeof(buffer), "%Y-%m-%d %H:%M:%S UTC", &tm);
    return buffer;
}

std::string fmt_bytes(double n) {
    static const char* units[] = {"B", "KiB", "MiB", "GiB", "TiB"};
    char buffer[32];
    for (const char* unit : units) {
        if (n < 1024 || unit == std::string("TiB")) {
            if (unit == std::string("B"))
                std::snprintf(buffer, sizeof(buffer), "%d B", static_cast<int>(n));
            else
                std::snprintf(buffer, sizeof(buffer), "%.1f %s", n, unit);
            return buffer;
        }
        n /= 1024;
    }
    return "0 B";
}

} // namespace

std::string login_page(const std::string& nonce, const std::string& error) {
    const std::string body =
        alert(error) +
        "<form method=\"post\" action=\"/login\"><p><label for=\"user\">Usuario</label><br>"
        "<input id=\"user\" name=\"user\" type=\"text\" autocomplete=\"username\" required autofocus></p>"
        "<p><label for=\"password\">Contraseña</label><br>"
        "<input id=\"password\" name=\"password\" type=\"password\" autocomplete=\"current-password\" required></p>"
        "<p><button type=\"submit\">Continuar</button></p></form>";
    return layout("Iniciar sesión", body, nonce);
}

std::string totp_page(const std::string& nonce, const std::string& csrf, const std::string& error) {
    const std::string body =
        alert(error) +
        "<form method=\"post\" action=\"/login/2fa\">" + hidden(csrf) +
        "<p><label for=\"code\">Código de la aplicación de autenticación (6 dígitos) o código de "
        "recuperación</label><br>"
        "<input id=\"code\" name=\"code\" type=\"text\" inputmode=\"text\" autocomplete=\"one-time-code\" "
        "required autofocus></p><p><button type=\"submit\">Entrar</button></p></form>";
    return layout("Segundo factor", body, nonce);
}

std::string error_page(const std::string& nonce, const std::string& title, const std::string& text) {
    return layout(title, "<p>" + esc(text) + "</p>", nonce);
}

std::string dashboard(const std::string& nonce, const std::string& user, const std::string& csrf,
                      const std::string& service, const Json& connections, std::int64_t users,
                      const std::string& flash,
                      const std::vector<std::pair<std::string, CertInfo>>& certs) {
    std::string count = "no disponible (servicio parado o sin datos)";
    if (connections.is_object())
        count = std::to_string(connections.get("connections").array.size());
    std::string soon;
    for (const auto& item : certs) {
        if (item.second.expired || item.second.expires_within_30_days) {
            if (!soon.empty()) soon += ", ";
            soon += item.first;
        }
    }
    const std::string warn = soon.empty() ? "" :
        alert("Revisa el certificado: " + soon + " caduca pronto o ya caducó.");
    const std::string body =
        status(message_for(flash)) + warn +
        "<h2>Estado</h2><ul><li>Servicio: " + esc(service) +
        "</li><li>Conexiones emparejadas ahora: " + esc(count) +
        "</li><li>Usuarios de emisores: " + std::to_string(users) + "</li></ul>";
    return layout("Resumen", body, nonce, "/", user, csrf);
}

std::string connections_page(const std::string& nonce, const std::string& user,
                             const std::string& csrf, const Json& data, const std::string& flash) {
    std::string content;
    if (!data.is_object()) {
        content = "<p>No hay datos del servicio. Comprueba que está en ejecución.</p>";
    } else {
        std::string rows;
        for (const Json& item : data.get("connections").array) {
            const std::string ident = item.get_str("id");
            const std::string started =
                item.get("started").is_num() ? fmt_time(item.get("started").as_num()) : "?";
            rows += "<tr><th scope=\"row\">" + esc(ident.substr(0, 8)) + "</th><td>" + esc(started) +
                    "</td><td>" + esc(fmt_bytes(item.get("sent_bytes").as_num())) + "</td><td>" +
                    esc(fmt_bytes(item.get("received_bytes").as_num())) + "</td><td>"
                    "<form method=\"post\" action=\"/connections/disconnect\">" + hidden(csrf) +
                    "<input type=\"hidden\" name=\"id\" value=\"" + esc(ident) + "\">"
                    "<button type=\"submit\" aria-label=\"Desconectar la conexión " + esc(ident.substr(0, 8)) +
                    "\">Desconectar</button></form></td></tr>";
        }
        const std::string table = rows.empty() ? "<p>No hay conexiones emparejadas.</p>" :
            "<table><caption>Conexiones emparejadas</caption><thead><tr>"
            "<th scope=\"col\">Identificador</th><th scope=\"col\">Inicio</th><th scope=\"col\">Enviado</th>"
            "<th scope=\"col\">Recibido</th><th scope=\"col\">Acción</th></tr></thead><tbody>" + rows +
            "</tbody></table>";
        content = "<p>Pendientes de emparejar: " + std::to_string(data.get_int("pending")) +
                  ". Tráfico total: " + esc(fmt_bytes(data.get("total_bytes").as_num())) +
                  ". Dato de hace " + std::to_string(data.get_int("age")) + " segundos.</p>" + table;
    }
    const std::string body = status(message_for(flash)) + content +
                             "<p><a href=\"/connections\">Actualizar</a></p>";
    return layout("Emisores conectados", body, nonce, "/connections", user, csrf);
}

std::string users_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                       const Json& users, const std::string& flash, const std::string& error) {
    std::vector<std::string> names;
    for (const auto& entry : users.object) names.push_back(entry.first);
    std::sort(names.begin(), names.end());
    std::string rows;
    for (const std::string& name : names) {
        const Json& info = users.get(name);
        const bool enabled = info.get_bool("enabled");
        const bool distribution = info.get_bool("distribution");
        const std::string q = esc(name);
        rows += "<tr><th scope=\"row\">" + q + "</th><td>" + (enabled ? "Activo" : "Desactivado") +
                "</td><td>" + (distribution ? "Sí" : "No") + "</td><td>"
                "<form method=\"post\" action=\"/users/update\">" + hidden(csrf) +
                "<input type=\"hidden\" name=\"name\" value=\"" + q + "\">"
                "<label for=\"a-" + q + "\" class=\"skip\">Acción para " + q + "</label>"
                "<select id=\"a-" + q + "\" name=\"action\"><option value=\"toggle\">" +
                (enabled ? "Desactivar" : "Activar") +
                "</option><option value=\"distribution\">" + (distribution ? "Quitar" : "Permitir") +
                " distribución</option></select> "
                "<button type=\"submit\">Aplicar a " + q + "</button></form> "
                "<a href=\"/users/delete?name=" + q + "\">Eliminar " + q + "</a></td></tr>";
    }
    const std::string table = rows.empty() ? "<p>No hay usuarios.</p>" :
        "<table><caption>Usuarios de emisores</caption><thead><tr><th scope=\"col\">Nombre</th>"
        "<th scope=\"col\">Estado</th><th scope=\"col\">Distribución</th><th scope=\"col\">Acciones</th></tr>"
        "</thead><tbody>" + rows + "</tbody></table>";
    const std::string form =
        "<h2>Crear o cambiar contraseña de un usuario</h2><form method=\"post\" action=\"/users/create\">" +
        hidden(csrf) +
        "<p><label for=\"nname\">Nombre de usuario</label><br><input id=\"nname\" name=\"name\" type=\"text\" "
        "required maxlength=\"128\"></p><p><label for=\"npass\">Contraseña (mínimo 10 caracteres)</label><br>"
        "<input id=\"npass\" name=\"password\" type=\"password\" autocomplete=\"new-password\" required></p>"
        "<p><button type=\"submit\">Guardar usuario</button></p></form>";
    return layout("Usuarios", status(message_for(flash)) + alert(error) + table + form, nonce,
                  "/users", user, csrf);
}

std::string delete_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                        const std::string& name) {
    const std::string body =
        "<p>¿Eliminar al usuario " + esc(name) + "? No se puede deshacer.</p>"
        "<form method=\"post\" action=\"/users/delete\">" + hidden(csrf) +
        "<input type=\"hidden\" name=\"name\" value=\"" + esc(name) + "\">"
        "<p><button type=\"submit\">Sí, eliminar</button> <a href=\"/users\">Cancelar</a></p></form>";
    return layout("Eliminar usuario", body, nonce, "/users", user, csrf);
}

std::string service_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                         const std::string& state, const std::string& flash,
                         const std::string& error) {
    std::string buttons;
    const std::pair<const char*, const char*> actions[] = {
        {"start", "Iniciar"}, {"stop", "Detener"}, {"restart", "Reiniciar"},
    };
    for (const auto& action : actions)
        buttons += "<form method=\"post\" action=\"/service\">" + hidden(csrf) +
                   "<input type=\"hidden\" name=\"action\" value=\"" + action.first + "\">"
                   "<button type=\"submit\">" + action.second + "</button></form>";
    const std::string body = status(message_for(flash)) + alert(error) +
                             "<p>Estado actual: " + esc(state) + "</p><h2>Acciones</h2>" + buttons;
    return layout("Servicio", body, nonce, "/service", user, csrf);
}

std::string certificate_page(const std::string& nonce, const std::string& user,
                             const std::string& csrf,
                             const std::vector<std::pair<std::string, std::string>>& certs) {
    std::string sections;
    for (const auto& item : certs) {
        CertInfo info;
        if (!certificate_info(item.second, info)) {
            sections += "<h2>" + esc(item.first) + "</h2><p>No encontrado o ilegible: " +
                        esc(item.second) + "</p>";
            continue;
        }
        const std::string flag = info.expired ? "CADUCADO"
                                 : info.expires_within_30_days ? "caduca en menos de 30 días"
                                                               : "vigente";
        sections += "<h2>" + esc(item.first) + "</h2><ul><li>Archivo: " + esc(item.second) +
                    "</li><li>Sujeto: " + esc(info.subject.empty() ? "?" : info.subject) +
                    "</li><li>Válido hasta: " + esc(info.not_after.empty() ? "?" : info.not_after) +
                    "</li><li>Estado: " + esc(flag) +
                    "</li><li>Huella SHA-256: " + esc(info.fingerprint.empty() ? "?" : info.fingerprint) +
                    "</li></ul>";
    }
    const std::string note =
        "<p>El panel solo muestra el estado. Para renovar, sustituye los archivos del certificado y reinicia "
        "el servicio (ver la documentación). Con el puerto 80 ocupado usa validación DNS-01.</p>";
    return layout("Certificado", sections + note, nonce, "/certificate", user, csrf);
}

std::string blocked_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                         const Json& entries, const std::string& flash, const std::string& error) {
    std::vector<Json> sorted = entries.array;
    std::sort(sorted.begin(), sorted.end(),
              [](const Json& a, const Json& b) { return a.get("since").as_num() > b.get("since").as_num(); });
    std::string rows;
    for (const Json& item : sorted) {
        const std::string ip = item.get_str("ip");
        const std::string until =
            item.get("until").as_num() > 0 ? fmt_time(item.get("until").as_num()) : "Sin caducidad";
        rows += "<tr><th scope=\"row\">" + esc(ip) + "</th><td>" + esc(item.get_str("reason")) +
                "</td><td>" + (item.get("since").as_num() > 0 ? esc(fmt_time(item.get("since").as_num())) : "?") +
                "</td><td>" + esc(until) + "</td><td>"
                "<form method=\"post\" action=\"/blocked/remove\">" + hidden(csrf) +
                "<input type=\"hidden\" name=\"ip\" value=\"" + esc(ip) + "\">"
                "<button type=\"submit\" aria-label=\"Desbloquear " + esc(ip) +
                "\">Desbloquear</button></form></td></tr>";
    }
    const std::string table = rows.empty() ? "<p>No hay direcciones bloqueadas.</p>" :
        "<table><caption>Direcciones bloqueadas</caption><thead><tr><th scope=\"col\">Dirección</th>"
        "<th scope=\"col\">Motivo</th><th scope=\"col\">Desde</th><th scope=\"col\">Hasta</th>"
        "<th scope=\"col\">Acción</th></tr></thead><tbody>" + rows + "</tbody></table>";
    const std::string form =
        "<h2>Bloquear una dirección</h2><p>Se aplica al panel, al puente de audio y a la distribución.</p>"
        "<form method=\"post\" action=\"/blocked/add\">" + hidden(csrf) +
        "<p><label for=\"ip\">Dirección IP o red (por ejemplo 203.0.113.5 "
        "o 203.0.113.0/24)</label><br><input id=\"ip\" name=\"ip\" type=\"text\" required></p>"
        "<p><label for=\"dur\">Duración</label><br><select id=\"dur\" name=\"duration\">"
        "<option value=\"1h\">1 hora</option><option value=\"24h\" selected>24 horas</option>"
        "<option value=\"7d\">7 días</option><option value=\"forever\">Sin caducidad</option></select></p>"
        "<p><label for=\"why\">Motivo (opcional)</label><br><input id=\"why\" name=\"reason\" type=\"text\" "
        "maxlength=\"60\"></p><p><button type=\"submit\">Bloquear</button></p></form>";
    const std::string note =
        "<p>Además, el sistema bloquea solo 24 horas a una IP tras 10 intentos fallidos en 10 minutos.</p>";
    return layout("IP bloqueadas", status(message_for(flash)) + alert(error) + table + form + note,
                  nonce, "/blocked", user, csrf);
}

std::string security_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                          std::int64_t remaining, const std::string& flash,
                          const std::string& error, const std::vector<std::string>& new_codes) {
    std::string codes;
    if (!new_codes.empty()) {
        std::string items;
        for (const std::string& code : new_codes) items += "<li>" + esc(code) + "</li>";
        codes = "<h2>Códigos de recuperación nuevos</h2><p>Guárdalos ahora. No se volverán a mostrar. "
                "Cada uno vale una sola vez.</p><ol>" + items + "</ol>";
    }
    const std::string body =
        status(message_for(flash)) + alert(error) + codes +
        "<p>Códigos de recuperación sin usar: " + std::to_string(remaining) + ".</p>"
        "<h2>Cambiar contraseña</h2><form method=\"post\" action=\"/security/password\">" + hidden(csrf) +
        "<p><label for=\"cur\">Contraseña actual</label><br><input id=\"cur\" name=\"current\" type=\"password\" "
        "autocomplete=\"current-password\" required></p><p><label for=\"new\">Contraseña nueva (mínimo 12 caracteres)"
        "</label><br><input id=\"new\" name=\"new\" type=\"password\" autocomplete=\"new-password\" required></p>"
        "<p><button type=\"submit\">Cambiar contraseña</button></p></form>"
        "<h2>Generar códigos de recuperación nuevos</h2><form method=\"post\" action=\"/security/codes\">" +
        hidden(csrf) +
        "<p><label for=\"tc\">Código actual de la aplicación de autenticación</label><br>"
        "<input id=\"tc\" name=\"code\" type=\"text\" autocomplete=\"one-time-code\" required></p>"
        "<p><button type=\"submit\">Generar códigos</button></p></form>";
    return layout("Seguridad", body, nonce, "/security", user, csrf);
}

} // namespace srb::pages
