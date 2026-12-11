#include "json.hpp"

#include <cctype>
#include <cmath>
#include <cstdio>
#include <fstream>
#include <sstream>

namespace srb {

namespace {
const Json kNull;
}

bool Json::has(const std::string& key) const {
    if (type != Obj) return false;
    for (const auto& item : object)
        if (item.first == key) return true;
    return false;
}

const Json& Json::get(const std::string& key) const { return get(key, kNull); }

const Json& Json::get(const std::string& key, const Json& fallback) const {
    if (type != Obj) return fallback;
    for (const auto& item : object)
        if (item.first == key) return item.second;
    return fallback;
}

std::string Json::get_str(const std::string& key, const std::string& fallback) const {
    const Json& value = get(key);
    return value.is_str() ? value.str : fallback;
}

std::int64_t Json::get_int(const std::string& key, std::int64_t fallback) const {
    const Json& value = get(key);
    return value.is_num() ? static_cast<std::int64_t>(value.number) : fallback;
}

bool Json::get_bool(const std::string& key, bool fallback) const {
    const Json& value = get(key);
    return value.is_bool() ? value.boolean : fallback;
}

void Json::set(const std::string& key, const Json& value) {
    if (type != Obj) { type = Obj; object.clear(); }
    for (auto& item : object) {
        if (item.first == key) { item.second = value; return; }
    }
    object.emplace_back(key, value);
}

void Json::push(const Json& value) {
    if (type != Arr) { type = Arr; array.clear(); }
    array.push_back(value);
}

void Json::skip_ws(const std::string& text, std::size_t& pos) {
    while (pos < text.size() &&
           (text[pos] == ' ' || text[pos] == '\t' || text[pos] == '\n' || text[pos] == '\r'))
        ++pos;
}

static void append_utf8(std::string& out, unsigned code) {
    if (code < 0x80) {
        out.push_back(static_cast<char>(code));
    } else if (code < 0x800) {
        out.push_back(static_cast<char>(0xC0 | (code >> 6)));
        out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    } else if (code < 0x10000) {
        out.push_back(static_cast<char>(0xE0 | (code >> 12)));
        out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    } else {
        out.push_back(static_cast<char>(0xF0 | (code >> 18)));
        out.push_back(static_cast<char>(0x80 | ((code >> 12) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (code & 0x3F)));
    }
}

std::string Json::parse_string(const std::string& text, std::size_t& pos) {
    // text[pos] == '"'
    ++pos;
    std::string out;
    while (pos < text.size()) {
        const char ch = text[pos++];
        if (ch == '"') return out;
        if (ch == '\\') {
            if (pos >= text.size()) throw JsonError("Escape incompleto");
            const char esc = text[pos++];
            switch (esc) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    if (pos + 4 > text.size()) throw JsonError("Escape \\u incompleto");
                    unsigned code = 0;
                    for (int i = 0; i < 4; ++i) {
                        const char h = text[pos++];
                        code <<= 4;
                        if (h >= '0' && h <= '9') code |= h - '0';
                        else if (h >= 'a' && h <= 'f') code |= h - 'a' + 10;
                        else if (h >= 'A' && h <= 'F') code |= h - 'A' + 10;
                        else throw JsonError("Escape \\u no válido");
                    }
                    if (code >= 0xD800 && code <= 0xDBFF && pos + 6 <= text.size() &&
                        text[pos] == '\\' && text[pos + 1] == 'u') {
                        unsigned low = 0;
                        std::size_t save = pos;
                        pos += 2;
                        bool ok = true;
                        for (int i = 0; i < 4; ++i) {
                            const char h = text[pos++];
                            low <<= 4;
                            if (h >= '0' && h <= '9') low |= h - '0';
                            else if (h >= 'a' && h <= 'f') low |= h - 'a' + 10;
                            else if (h >= 'A' && h <= 'F') low |= h - 'A' + 10;
                            else { ok = false; break; }
                        }
                        if (ok && low >= 0xDC00 && low <= 0xDFFF) {
                            code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00);
                        } else {
                            pos = save;
                        }
                    }
                    append_utf8(out, code);
                    break;
                }
                default: throw JsonError("Escape no válido");
            }
        } else {
            out.push_back(ch);
        }
    }
    throw JsonError("Cadena sin cerrar");
}

Json Json::parse_value(const std::string& text, std::size_t& pos, int depth) {
    if (depth > 200) throw JsonError("JSON demasiado profundo");
    skip_ws(text, pos);
    if (pos >= text.size()) throw JsonError("JSON incompleto");
    const char ch = text[pos];
    if (ch == '{') {
        ++pos;
        Json out = make_object();
        skip_ws(text, pos);
        if (pos < text.size() && text[pos] == '}') { ++pos; return out; }
        for (;;) {
            skip_ws(text, pos);
            if (pos >= text.size() || text[pos] != '"') throw JsonError("Clave esperada");
            std::string key = parse_string(text, pos);
            skip_ws(text, pos);
            if (pos >= text.size() || text[pos] != ':') throw JsonError("':' esperado");
            ++pos;
            out.set(key, parse_value(text, pos, depth + 1));
            skip_ws(text, pos);
            if (pos >= text.size()) throw JsonError("Objeto sin cerrar");
            if (text[pos] == ',') { ++pos; continue; }
            if (text[pos] == '}') { ++pos; return out; }
            throw JsonError("Objeto mal formado");
        }
    }
    if (ch == '[') {
        ++pos;
        Json out = make_array();
        skip_ws(text, pos);
        if (pos < text.size() && text[pos] == ']') { ++pos; return out; }
        for (;;) {
            out.push(parse_value(text, pos, depth + 1));
            skip_ws(text, pos);
            if (pos >= text.size()) throw JsonError("Lista sin cerrar");
            if (text[pos] == ',') { ++pos; continue; }
            if (text[pos] == ']') { ++pos; return out; }
            throw JsonError("Lista mal formada");
        }
    }
    if (ch == '"') return make_str(parse_string(text, pos));
    if (ch == 't') {
        if (text.compare(pos, 4, "true") != 0) throw JsonError("Literal no válido");
        pos += 4;
        return make_bool(true);
    }
    if (ch == 'f') {
        if (text.compare(pos, 5, "false") != 0) throw JsonError("Literal no válido");
        pos += 5;
        return make_bool(false);
    }
    if (ch == 'n') {
        if (text.compare(pos, 4, "null") != 0) throw JsonError("Literal no válido");
        pos += 4;
        return Json();
    }
    std::size_t start = pos;
    if (ch == '-') ++pos;
    while (pos < text.size() && (std::isdigit(static_cast<unsigned char>(text[pos])) ||
                                 text[pos] == '.' || text[pos] == 'e' || text[pos] == 'E' ||
                                 text[pos] == '+' || text[pos] == '-'))
        ++pos;
    if (pos == start || (pos == start + 1 && text[start] == '-')) throw JsonError("Número no válido");
    try {
        return make_num(std::stod(text.substr(start, pos - start)));
    } catch (const std::exception&) {
        throw JsonError("Número no válido");
    }
}

Json Json::parse(const std::string& text) {
    std::size_t pos = 0;
    Json out = parse_value(text, pos, 0);
    skip_ws(text, pos);
    if (pos != text.size()) throw JsonError("Contenido tras el JSON");
    return out;
}

Json Json::parse_file(const std::string& path, const Json& fallback) {
    std::ifstream stream(path, std::ios::binary);
    if (!stream) return fallback;
    std::ostringstream buffer;
    buffer << stream.rdbuf();
    try {
        return parse(buffer.str());
    } catch (const JsonError&) {
        return fallback;
    }
}

void Json::dump_to(std::string& out, int indent, int level) const {
    const std::string pad(indent ? static_cast<std::size_t>(indent) * (level + 1) : 0, ' ');
    const std::string close_pad(indent ? static_cast<std::size_t>(indent) * level : 0, ' ');
    switch (type) {
        case Null: out += "null"; break;
        case Bool: out += boolean ? "true" : "false"; break;
        case Num: {
            char buffer[64];
            if (number == std::floor(number) && std::fabs(number) < 9.0e15) {
                std::snprintf(buffer, sizeof(buffer), "%.0f", number);
            } else {
                std::snprintf(buffer, sizeof(buffer), "%.17g", number);
            }
            out += buffer;
            break;
        }
        case Str: {
            out.push_back('"');
            for (unsigned char ch : str) {
                switch (ch) {
                    case '"': out += "\\\""; break;
                    case '\\': out += "\\\\"; break;
                    case '\b': out += "\\b"; break;
                    case '\f': out += "\\f"; break;
                    case '\n': out += "\\n"; break;
                    case '\r': out += "\\r"; break;
                    case '\t': out += "\\t"; break;
                    default:
                        if (ch < 0x20) {
                            char esc[8];
                            std::snprintf(esc, sizeof(esc), "\\u%04x", ch);
                            out += esc;
                        } else {
                            out.push_back(static_cast<char>(ch));
                        }
                }
            }
            out.push_back('"');
            break;
        }
        case Arr: {
            out.push_back('[');
            bool first = true;
            for (const auto& item : array) {
                if (!first) out.push_back(',');
                first = false;
                if (indent) { out.push_back('\n'); out += pad; }
                item.dump_to(out, indent, level + 1);
            }
            if (indent && !array.empty()) { out.push_back('\n'); out += close_pad; }
            out.push_back(']');
            break;
        }
        case Obj: {
            out.push_back('{');
            bool first = true;
            for (const auto& item : object) {
                if (!first) out.push_back(',');
                first = false;
                if (indent) { out.push_back('\n'); out += pad; }
                Json::make_str(item.first).dump_to(out, 0, 0);
                out.push_back(':');
                if (indent) out.push_back(' ');
                item.second.dump_to(out, indent, level + 1);
            }
            if (indent && !object.empty()) { out.push_back('\n'); out += close_pad; }
            out.push_back('}');
            break;
        }
    }
}

std::string Json::dump(int indent) const {
    std::string out;
    dump_to(out, indent, 0);
    return out;
}

} // namespace srb
