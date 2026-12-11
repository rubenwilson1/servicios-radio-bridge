// Páginas HTML del panel: misma salida accesible que webpanel/pages.py,
// sin JavaScript, en castellano.
#pragma once
#include <cstdint>
#include <string>
#include <utility>
#include <vector>

#include "json.hpp"
#include "tls.hpp"

namespace srb::pages {

std::string login_page(const std::string& nonce, const std::string& error = "");
std::string totp_page(const std::string& nonce, const std::string& csrf, const std::string& error = "");
std::string error_page(const std::string& nonce, const std::string& title, const std::string& text);
std::string dashboard(const std::string& nonce, const std::string& user, const std::string& csrf,
                      const std::string& service, const Json& connections, std::int64_t users,
                      const std::string& flash,
                      const std::vector<std::pair<std::string, CertInfo>>& certs);
std::string connections_page(const std::string& nonce, const std::string& user,
                             const std::string& csrf, const Json& data, const std::string& flash);
std::string users_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                       const Json& users, const std::string& flash, const std::string& error = "");
std::string delete_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                        const std::string& name);
std::string service_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                         const std::string& state, const std::string& flash,
                         const std::string& error = "");
std::string certificate_page(const std::string& nonce, const std::string& user,
                             const std::string& csrf,
                             const std::vector<std::pair<std::string, std::string>>& certs);
std::string blocked_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                         const Json& entries, const std::string& flash,
                         const std::string& error = "");
std::string security_page(const std::string& nonce, const std::string& user, const std::string& csrf,
                          std::int64_t remaining, const std::string& flash,
                          const std::string& error = "",
                          const std::vector<std::string>& new_codes = {});

} // namespace srb::pages
