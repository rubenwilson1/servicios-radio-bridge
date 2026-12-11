# Servicios Radio Bridge nativo: compilación Linux sin Python.
# Con OpenSSL del sistema: cmake -B build && cmake --build build -j
# Con OpenSSL estático propio: cmake -B build -DOPENSSL_ROOT_DIR=$HOME/build/openssl-3.0.18
cmake_minimum_required(VERSION 3.16)
project(servicios_radio_bridge_native CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(OpenSSL REQUIRED)

add_executable(srbbridge
  main.cpp
  json.cpp
  util.cpp
  crypto.cpp
  store.cpp
  tls.cpp
  bridge_server.cpp
  distribution.cpp
  panel.cpp
  panel_pages.cpp
)

target_compile_options(srbbridge PRIVATE -Wall -Wextra -O2)
target_link_libraries(srbbridge PRIVATE OpenSSL::SSL OpenSSL::Crypto Threads::Threads ${CMAKE_DL_LIBS})

find_package(Threads REQUIRED)

install(TARGETS srbbridge RUNTIME DESTINATION bin)
