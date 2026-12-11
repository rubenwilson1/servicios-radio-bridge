// JSON mínimo para el puente nativo: parseo y serialización con el mismo
// formato que usan los archivos de estado del servicio Python (config.json,
// clients.json, panel-admin.json, blocked-ips.json, status.json...).
#pragma once
#include <cstdint>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace srb {

class JsonError : public std::runtime_error {
  public:
    using std::runtime_error::runtime_error;
};

class Json {
  public:
    enum Type { Null, Bool, Num, Str, Arr, Obj };

    Type type = Null;
    bool boolean = false;
    double number = 0.0;
    std::string str;
    std::vector<Json> array;
    std::vector<std::pair<std::string, Json>> object;

    Json() = default;
    static Json make_bool(bool v) { Json j; j.type = Bool; j.boolean = v; return j; }
    static Json make_num(double v) { Json j; j.type = Num; j.number = v; return j; }
    static Json make_int(std::int64_t v) { Json j; j.type = Num; j.number = static_cast<double>(v); return j; }
    static Json make_str(const std::string& v) { Json j; j.type = Str; j.str = v; return j; }
    static Json make_str(const char* v) { return make_str(std::string(v ? v : "")); }
    static Json make_array() { Json j; j.type = Arr; return j; }
    static Json make_object() { Json j; j.type = Obj; return j; }

    bool is_null() const { return type == Null; }
    bool is_bool() const { return type == Bool; }
    bool is_num() const { return type == Num; }
    bool is_str() const { return type == Str; }
    bool is_array() const { return type == Arr; }
    bool is_object() const { return type == Obj; }

    bool as_bool(bool fallback = false) const { return type == Bool ? boolean : fallback; }
    double as_num(double fallback = 0.0) const { return type == Num ? number : fallback; }
    std::int64_t as_int(std::int64_t fallback = 0) const {
        return type == Num ? static_cast<std::int64_t>(number) : fallback;
    }
    std::string as_str(const std::string& fallback = "") const { return type == Str ? str : fallback; }

    bool has(const std::string& key) const;
    const Json& get(const std::string& key) const;           // Null si falta
    const Json& get(const std::string& key, const Json& fallback) const;
    std::string get_str(const std::string& key, const std::string& fallback = "") const;
    std::int64_t get_int(const std::string& key, std::int64_t fallback = 0) const;
    bool get_bool(const std::string& key, bool fallback = false) const;

    void set(const std::string& key, const Json& value);     // crea o sustituye
    void push(const Json& value);

    static Json parse(const std::string& text);              // lanza JsonError
    static Json parse_file(const std::string& path, const Json& fallback);

    std::string dump(int indent = 0) const;

  private:
    static void skip_ws(const std::string& text, std::size_t& pos);
    static Json parse_value(const std::string& text, std::size_t& pos, int depth);
    static std::string parse_string(const std::string& text, std::size_t& pos);
    void dump_to(std::string& out, int indent, int level) const;
};

} // namespace srb
