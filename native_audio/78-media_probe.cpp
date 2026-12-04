// Servicios Radio Broadcaster - sonda rapida de medios en C++.
//
// 1) srb_media_duration: duracion leyendo solo cabeceras (WAV, FLAC, OGG
//    Vorbis/Opus, MP3 con cabecera Xing/Info/VBRI). No decodifica nada.
//    Devuelve 1 si la duracion es fiable, 0 si el formato no se puede resolver
//    solo con cabeceras (el llamador usa su camino Python), -1 si no abre.
// 2) srb_dir_list: lista los archivos de una carpeta filtrando por extension
//    sin hacer un stat por archivo.
// Sin UI, sin NVDA. Todo es C ABI y el llamador mantiene su respaldo Python.
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#define SRB_EXPORT __declspec(dllexport)
#else
#include <dirent.h>
#include <sys/stat.h>
#define SRB_EXPORT __attribute__((visibility("default")))
#endif

namespace {

#if defined(_WIN32)
std::wstring widen(const char* utf8) {
    int n = MultiByteToWideChar(CP_UTF8, 0, utf8, -1, nullptr, 0);
    if (n <= 0) return std::wstring();
    std::wstring out(static_cast<std::size_t>(n), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8, -1, &out[0], n);
    out.resize(static_cast<std::size_t>(n) - 1);
    return out;
}
std::string narrow(const wchar_t* wide) {
    int n = WideCharToMultiByte(CP_UTF8, 0, wide, -1, nullptr, 0, nullptr, nullptr);
    if (n <= 0) return std::string();
    std::string out(static_cast<std::size_t>(n), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide, -1, &out[0], n, nullptr, nullptr);
    out.resize(static_cast<std::size_t>(n) - 1);
    return out;
}
std::FILE* open_read(const char* path) {
    std::wstring w = widen(path);
    return w.empty() ? nullptr : _wfopen(w.c_str(), L"rb");
}
#else
std::FILE* open_read(const char* path) { return std::fopen(path, "rb"); }
#endif

struct File {
    std::FILE* f = nullptr;
    std::uint64_t size = 0;
    explicit File(const char* path) {
        f = open_read(path);
        if (!f) return;
        if (std::fseek(f, 0, SEEK_END) == 0) {
            long long end = static_cast<long long>(std::ftell(f));
            if (end > 0) size = static_cast<std::uint64_t>(end);
        }
        std::fseek(f, 0, SEEK_SET);
    }
    ~File() { if (f) std::fclose(f); }
    bool ok() const { return f != nullptr; }
    bool read_at(std::uint64_t pos, void* dst, std::size_t n) {
        if (pos + n > size) return false;
        if (std::fseek(f, static_cast<long>(pos), SEEK_SET) != 0) return false;
        return std::fread(dst, 1, n, f) == n;
    }
    // Lee hasta n bytes; devuelve los leidos.
    std::size_t read_some(std::uint64_t pos, void* dst, std::size_t n) {
        if (pos >= size) return 0;
        if (pos + n > size) n = static_cast<std::size_t>(size - pos);
        if (std::fseek(f, static_cast<long>(pos), SEEK_SET) != 0) return 0;
        return std::fread(dst, 1, n, f);
    }
};

std::uint32_t le32(const unsigned char* p) {
    return static_cast<std::uint32_t>(p[0]) | (static_cast<std::uint32_t>(p[1]) << 8) |
           (static_cast<std::uint32_t>(p[2]) << 16) | (static_cast<std::uint32_t>(p[3]) << 24);
}
std::uint32_t be32(const unsigned char* p) {
    return static_cast<std::uint32_t>(p[3]) | (static_cast<std::uint32_t>(p[2]) << 8) |
           (static_cast<std::uint32_t>(p[1]) << 16) | (static_cast<std::uint32_t>(p[0]) << 24);
}
std::uint16_t le16(const unsigned char* p) {
    return static_cast<std::uint16_t>(p[0] | (p[1] << 8));
}
std::uint64_t le64(const unsigned char* p) {
    return static_cast<std::uint64_t>(le32(p)) | (static_cast<std::uint64_t>(le32(p + 4)) << 32);
}

int probe_wav(File& file, double* seconds) {
    unsigned char head[12];
    if (!file.read_at(0, head, 12)) return 0;
    std::uint64_t pos = 12;
    std::uint32_t rate = 0, block_align = 0;
    bool have_fmt = false;
    for (int guard = 0; guard < 64; ++guard) {
        unsigned char ch[8];
        if (!file.read_at(pos, ch, 8)) return 0;
        std::uint64_t size = le32(ch + 4);
        std::uint64_t body = pos + 8;
        if (std::memcmp(ch, "fmt ", 4) == 0) {
            unsigned char fmt[16];
            if (size < 16 || !file.read_at(body, fmt, 16)) return 0;
            unsigned tag = le16(fmt);
            if (tag != 1 && tag != 3 && tag != 0xFFFE) return 0;
            rate = le32(fmt + 4);
            block_align = le16(fmt + 12);
            have_fmt = true;
        } else if (std::memcmp(ch, "data", 4) == 0) {
            if (!have_fmt || rate == 0 || block_align == 0) return 0;
            std::uint64_t avail = file.size > body ? file.size - body : 0;
            if (size == 0 || size == 0xFFFFFFFFu || size > avail) size = avail;
            *seconds = static_cast<double>(size / block_align) / static_cast<double>(rate);
            return 1;
        }
        pos = body + size + (size & 1);
    }
    return 0;
}

int probe_flac(File& file, double* seconds) {
    unsigned char b[8 + 34];
    if (!file.read_at(0, b, sizeof(b))) return 0;
    if (std::memcmp(b, "fLaC", 4) != 0 || (b[4] & 0x7F) != 0) return 0;
    const unsigned char* s = b + 8;
    std::uint32_t rate = (static_cast<std::uint32_t>(s[10]) << 12) |
                         (static_cast<std::uint32_t>(s[11]) << 4) | (s[12] >> 4);
    std::uint64_t total = (static_cast<std::uint64_t>(s[13] & 0x0F) << 32) | be32(s + 14);
    if (rate == 0 || total == 0) return 0;
    *seconds = static_cast<double>(total) / static_cast<double>(rate);
    return 1;
}

int probe_ogg(File& file, double* seconds) {
    unsigned char page[27 + 255 + 64];
    std::size_t got = file.read_some(0, page, sizeof(page));
    if (got < 28 || std::memcmp(page, "OggS", 4) != 0) return 0;
    std::size_t segs = page[26];
    std::size_t payload = 27 + segs;
    if (payload + 19 > got) return 0;
    const unsigned char* p = page + payload;
    double rate = 0.0;
    double preskip = 0.0;
    if (std::memcmp(p, "OpusHead", 8) == 0) {
        preskip = le16(p + 10);
        rate = 48000.0;
    } else if (p[0] == 1 && std::memcmp(p + 1, "vorbis", 6) == 0) {
        rate = le32(p + 12);
    } else {
        return 0;
    }
    if (rate <= 0.0) return 0;
    const std::size_t tail_cap = 65536;
    std::vector<unsigned char> tail(tail_cap);
    std::uint64_t start = file.size > tail_cap ? file.size - tail_cap : 0;
    std::size_t n = file.read_some(start, tail.data(), tail_cap);
    if (n < 27) return 0;
    for (std::size_t i = n - 27 + 1; i-- > 0;) {
        if (std::memcmp(&tail[i], "OggS", 4) == 0) {
            std::uint64_t granule = le64(&tail[i + 6]);
            if (granule == 0xFFFFFFFFFFFFFFFFull) return 0;
            double samples = static_cast<double>(granule) - preskip;
            if (samples <= 0.0) return 0;
            *seconds = samples / rate;
            return 1;
        }
    }
    return 0;
}

int probe_mp3(File& file, double* seconds) {
    unsigned char id3[10];
    std::uint64_t pos = 0;
    if (file.read_at(0, id3, 10) && std::memcmp(id3, "ID3", 3) == 0) {
        std::uint64_t tag = (static_cast<std::uint64_t>(id3[6] & 0x7F) << 21) |
                            (static_cast<std::uint64_t>(id3[7] & 0x7F) << 14) |
                            (static_cast<std::uint64_t>(id3[8] & 0x7F) << 7) | (id3[9] & 0x7F);
        pos = 10 + tag;
    }
    unsigned char buf[8192];
    std::size_t got = file.read_some(pos, buf, sizeof(buf));
    static const int kRates[3][3] = {{44100, 48000, 32000}, {22050, 24000, 16000},
                                     {11025, 12000, 8000}};
    for (std::size_t i = 0; i + 4 <= got; ++i) {
        if (buf[i] != 0xFF || (buf[i + 1] & 0xE0) != 0xE0) continue;
        int version = (buf[i + 1] >> 3) & 3;  // 3=MPEG1, 2=MPEG2, 0=MPEG2.5
        int layer = (buf[i + 1] >> 1) & 3;    // 1=Layer III
        int rate_index = (buf[i + 2] >> 2) & 3;
        int bitrate_index = buf[i + 2] >> 4;
        if (version == 1 || layer != 1 || rate_index == 3 || bitrate_index == 0 ||
            bitrate_index == 15) {
            continue;
        }
        int row = version == 3 ? 0 : version == 2 ? 1 : 2;
        double rate = kRates[row][rate_index];
        bool mono = ((buf[i + 3] >> 6) & 3) == 3;
        int samples_per_frame = version == 3 ? 1152 : 576;
        std::size_t side = version == 3 ? (mono ? 17 : 32) : (mono ? 9 : 17);
        std::size_t xing = i + 4 + side + ((buf[i + 1] & 1) == 0 ? 2 : 0);
        if (xing + 12 <= got &&
            (std::memcmp(buf + xing, "Xing", 4) == 0 || std::memcmp(buf + xing, "Info", 4) == 0)) {
            std::uint32_t flags = be32(buf + xing + 4);
            if (flags & 1u) {
                std::uint32_t frames = be32(buf + xing + 8);
                if (frames == 0) return 0;
                *seconds = static_cast<double>(frames) * samples_per_frame / rate;
                return 1;
            }
            return 0;
        }
        std::size_t vbri = i + 4 + 32;
        if (vbri + 18 <= got && std::memcmp(buf + vbri, "VBRI", 4) == 0) {
            std::uint32_t frames = be32(buf + vbri + 14);
            if (frames == 0) return 0;
            *seconds = static_cast<double>(frames) * samples_per_frame / rate;
            return 1;
        }
        return 0;  // CBR sin cabecera: el conteo exacto lo hace el camino Python
    }
    return 0;
}

bool ends_with_ci(const std::string& name, const std::string& ext) {
    if (ext.empty() || name.size() < ext.size()) return false;
    std::size_t off = name.size() - ext.size();
    for (std::size_t i = 0; i < ext.size(); ++i) {
        char a = name[off + i];
        if (a >= 'A' && a <= 'Z') a = static_cast<char>(a - 'A' + 'a');
        if (a != ext[i]) return false;
    }
    return true;
}

bool name_matches(const std::string& name, const std::vector<std::string>& exts) {
    if (name.find('\n') != std::string::npos) return false;
    for (const std::string& ext : exts) {
        if (ends_with_ci(name, ext)) return true;
    }
    return false;
}

}  // namespace

extern "C" {

SRB_EXPORT int srb_media_probe_abi(void) { return 1; }

SRB_EXPORT int srb_media_duration(const char* path, double* seconds) {
    if (!path || !seconds) return -1;
    File file(path);
    if (!file.ok()) return -1;
    unsigned char magic[4];
    if (!file.read_at(0, magic, 4)) return 0;
    double value = 0.0;
    int status = 0;
    if (std::memcmp(magic, "RIFF", 4) == 0) status = probe_wav(file, &value);
    else if (std::memcmp(magic, "fLaC", 4) == 0) status = probe_flac(file, &value);
    else if (std::memcmp(magic, "OggS", 4) == 0) status = probe_ogg(file, &value);
    else status = probe_mp3(file, &value);
    if (status == 1 && value > 0.0) {
        *seconds = value;
        return 1;
    }
    return 0;
}

// Lista archivos (no carpetas) de `dir` cuyo nombre termina en alguna de las
// extensiones de `exts` (minusculas con punto, separadas por '\n').
// Escribe los nombres separados por '\n' en `buf`. `*needed` recibe los bytes
// necesarios (con terminador). Devuelve el numero de archivos, o -1 si no abre.
// Si cap es insuficiente devuelve igualmente el conteo; el llamador reintenta.
SRB_EXPORT int srb_dir_list(const char* dir, const char* exts, char* buf, std::size_t cap,
                            std::size_t* needed) {
    if (!dir || !exts || !needed) return -1;
    std::vector<std::string> wanted;
    {
        std::string all(exts);
        std::size_t start = 0;
        while (start <= all.size()) {
            std::size_t end = all.find('\n', start);
            if (end == std::string::npos) end = all.size();
            if (end > start) wanted.push_back(all.substr(start, end - start));
            start = end + 1;
        }
    }
    std::string joined;
    int count = 0;
#if defined(_WIN32)
    std::wstring pattern = widen(dir);
    if (pattern.empty()) return -1;
    if (pattern.back() != L'\\' && pattern.back() != L'/') pattern += L'\\';
    pattern += L'*';
    WIN32_FIND_DATAW data;
    HANDLE h = FindFirstFileW(pattern.c_str(), &data);
    if (h == INVALID_HANDLE_VALUE) return -1;
    do {
        if (data.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) continue;
        std::string name = narrow(data.cFileName);
        if (name.empty() || !name_matches(name, wanted)) continue;
        joined += name;
        joined += '\n';
        ++count;
    } while (FindNextFileW(h, &data));
    FindClose(h);
#else
    DIR* d = opendir(dir);
    if (!d) return -1;
    std::string base(dir);
    if (base.empty() || base.back() != '/') base += '/';
    while (dirent* e = readdir(d)) {
        std::string name(e->d_name);
        if (name == "." || name == ".." || !name_matches(name, wanted)) continue;
        bool regular = e->d_type == DT_REG;
        if (e->d_type == DT_UNKNOWN || e->d_type == DT_LNK) {
            struct stat st;
            regular = stat((base + name).c_str(), &st) == 0 && S_ISREG(st.st_mode);
        }
        if (!regular) continue;
        joined += name;
        joined += '\n';
        ++count;
    }
    closedir(d);
#endif
    *needed = joined.size() + 1;
    if (buf && cap >= *needed) std::memcpy(buf, joined.c_str(), *needed);
    return count;
}

}  // extern "C"
