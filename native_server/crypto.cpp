#include "crypto.hpp"
#include "util.hpp"

#include <cctype>
#include <cstring>

#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#include <openssl/rand.h>
#include <openssl/sha.h>

namespace srb {

std::string sha256_hex(const unsigned char* data, std::size_t size) {
    unsigned char digest[SHA256_DIGEST_LENGTH];
    EVP_Digest(data, size, digest, nullptr, EVP_sha256(), nullptr);
    return hex_encode(digest, sizeof(digest));
}

std::string sha256_hex(const std::string& data) {
    return sha256_hex(reinterpret_cast<const unsigned char*>(data.data()), data.size());
}

std::string pbkdf2_sha256(const std::string& password, const std::vector<unsigned char>& salt,
                          int iterations, std::size_t out_len) {
    std::vector<unsigned char> out(out_len);
    PKCS5_PBKDF2_HMAC(password.data(), static_cast<int>(password.size()),
                      salt.data(), static_cast<int>(salt.size()), iterations,
                      EVP_sha256(), static_cast<int>(out_len), out.data());
    return hex_encode(out);
}

bool scrypt_hash(const std::string& password, const std::vector<unsigned char>& salt,
                 std::uint64_t n, std::uint32_t r, std::uint32_t p,
                 std::vector<unsigned char>& out, std::size_t out_len) {
    out.assign(out_len, 0);
    // El panel Python usa maxmem=64 MiB; hay que dar margen sobre 128*N*r.
    const std::uint64_t maxmem = 128ull * 1024 * 1024;
    return EVP_PBE_scrypt(password.data(), password.size(), salt.data(), salt.size(),
                          n, r, p, maxmem, out.data(), out_len) == 1;
}

std::vector<unsigned char> hmac_sha1(const std::vector<unsigned char>& key, const std::string& data) {
    unsigned char mac[EVP_MAX_MD_SIZE];
    unsigned int size = 0;
    HMAC(EVP_sha1(), key.data(), static_cast<int>(key.size()),
         reinterpret_cast<const unsigned char*>(data.data()), data.size(), mac, &size);
    return std::vector<unsigned char>(mac, mac + size);
}

std::string hex_encode(const unsigned char* data, std::size_t size) {
    static const char* hex = "0123456789abcdef";
    std::string out;
    out.reserve(size * 2);
    for (std::size_t i = 0; i < size; ++i) {
        out.push_back(hex[data[i] >> 4]);
        out.push_back(hex[data[i] & 15]);
    }
    return out;
}

std::string hex_encode(const std::vector<unsigned char>& data) {
    return hex_encode(data.data(), data.size());
}

bool hex_decode(const std::string& text, std::vector<unsigned char>& out) {
    if (text.size() % 2) return false;
    out.clear();
    out.reserve(text.size() / 2);
    auto value = [](char ch) -> int {
        if (ch >= '0' && ch <= '9') return ch - '0';
        if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
        if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
        return -1;
    };
    for (std::size_t i = 0; i < text.size(); i += 2) {
        const int hi = value(text[i]);
        const int lo = value(text[i + 1]);
        if (hi < 0 || lo < 0) return false;
        out.push_back(static_cast<unsigned char>((hi << 4) | lo));
    }
    return true;
}

bool const_time_eq(const std::string& a, const std::string& b) {
    if (a.size() != b.size()) return false;
    return CRYPTO_memcmp(a.data(), b.data(), a.size()) == 0;
}

std::string base32_encode(const std::vector<unsigned char>& data) {
    static const char* alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
    std::string out;
    unsigned buffer = 0;
    int bits = 0;
    for (unsigned char ch : data) {
        buffer = (buffer << 8) | ch;
        bits += 8;
        while (bits >= 5) {
            out.push_back(alphabet[(buffer >> (bits - 5)) & 31]);
            bits -= 5;
        }
    }
    if (bits) out.push_back(alphabet[(buffer << (5 - bits)) & 31]);
    return out;
}

bool base32_decode(const std::string& text, std::vector<unsigned char>& out) {
    out.clear();
    unsigned buffer = 0;
    int bits = 0;
    for (char raw : text) {
        const char ch = static_cast<char>(std::toupper(static_cast<unsigned char>(raw)));
        if (ch == '=' || ch == ' ') continue;
        int value = -1;
        if (ch >= 'A' && ch <= 'Z') value = ch - 'A';
        else if (ch >= '2' && ch <= '7') value = ch - '2' + 26;
        else return false;
        buffer = (buffer << 5) | static_cast<unsigned>(value);
        bits += 5;
        if (bits >= 8) {
            out.push_back(static_cast<unsigned char>((buffer >> (bits - 8)) & 0xFF));
            bits -= 8;
        }
    }
    return true;
}

std::string hotp(const std::string& base32_secret, std::uint64_t counter, int digits) {
    std::vector<unsigned char> key;
    std::string cleaned;
    for (char ch : base32_secret)
        if (ch != ' ') cleaned.push_back(static_cast<char>(std::toupper(static_cast<unsigned char>(ch))));
    if (!base32_decode(cleaned, key)) return "";
    std::string message(8, '\0');
    for (int i = 7; i >= 0; --i) {
        message[static_cast<std::size_t>(i)] = static_cast<char>(counter & 0xFF);
        counter >>= 8;
    }
    const std::vector<unsigned char> mac = hmac_sha1(key, message);
    const int offset = mac.back() & 15;
    const std::uint32_t value =
        ((static_cast<std::uint32_t>(mac[offset]) & 0x7F) << 24) |
        (static_cast<std::uint32_t>(mac[offset + 1]) << 16) |
        (static_cast<std::uint32_t>(mac[offset + 2]) << 8) |
        static_cast<std::uint32_t>(mac[offset + 3]);
    std::uint32_t modulus = 1;
    for (int i = 0; i < digits; ++i) modulus *= 10;
    std::string out = std::to_string(value % modulus);
    while (out.size() < static_cast<std::size_t>(digits)) out.insert(out.begin(), '0');
    return out;
}

long long totp_verify(const std::string& base32_secret, const std::string& code,
                      long long last_counter, int window) {
    std::string cleaned;
    for (char ch : code)
        if (ch != ' ') cleaned.push_back(ch);
    if (cleaned.size() != 6) return -1;
    for (char ch : cleaned)
        if (!std::isdigit(static_cast<unsigned char>(ch))) return -1;
    const long long now = static_cast<long long>(now_seconds() / 30);
    long long accepted = -1;
    for (long long counter = now - window; counter <= now + window; ++counter) {
        if (const_time_eq(hotp(base32_secret, static_cast<std::uint64_t>(counter)), cleaned) &&
            counter > last_counter)
            accepted = counter;
    }
    return accepted;
}

} // namespace srb
