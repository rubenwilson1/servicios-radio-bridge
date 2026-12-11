// Criptografía del servidor nativo sobre OpenSSL: los mismos algoritmos y
// formatos que el servicio Python (hashlib/hmac/secrets).
#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace srb {

std::string sha256_hex(const std::string& data);
std::string sha256_hex(const unsigned char* data, std::size_t size);

// PBKDF2-HMAC-SHA256 (clientes del puente: 600000 iteraciones, sal de 16 B).
std::string pbkdf2_sha256(const std::string& password, const std::vector<unsigned char>& salt,
                          int iterations, std::size_t out_len = 32);

// scrypt con los parámetros del panel Python (N=32768, r=8, p=1, 32 B).
bool scrypt_hash(const std::string& password, const std::vector<unsigned char>& salt,
                 std::uint64_t n, std::uint32_t r, std::uint32_t p,
                 std::vector<unsigned char>& out, std::size_t out_len = 32);

std::vector<unsigned char> hmac_sha1(const std::vector<unsigned char>& key, const std::string& data);

std::string hex_encode(const unsigned char* data, std::size_t size);
std::string hex_encode(const std::vector<unsigned char>& data);
bool hex_decode(const std::string& text, std::vector<unsigned char>& out);

bool const_time_eq(const std::string& a, const std::string& b);

// TOTP (RFC 6238, SHA1, 6 dígitos, periodo 30), compatible con security.py.
std::string base32_encode(const std::vector<unsigned char>& data);
bool base32_decode(const std::string& text, std::vector<unsigned char>& out);
std::string hotp(const std::string& base32_secret, std::uint64_t counter, int digits = 6);
// Devuelve el contador aceptado o -1; no admite reutilizar un contador ya usado.
long long totp_verify(const std::string& base32_secret, const std::string& code,
                      long long last_counter, int window = 1);

} // namespace srb
