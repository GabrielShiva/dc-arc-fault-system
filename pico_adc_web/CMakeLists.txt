# == DO NOT EDIT THE FOLLOWING LINES for the Raspberry Pi Pico VS Code Extension to work ==
if(WIN32)
    set(USERHOME $ENV{USERPROFILE})
else()
    set(USERHOME $ENV{HOME})
endif()
set(sdkVersion 2.3.1)
set(toolchainVersion 15_2_Rel1)
set(picotoolVersion 2.3.1)
set(picoVscode ${USERHOME}/.pico-sdk/cmake/pico-vscode.cmake)
if (EXISTS ${picoVscode})
    include(${picoVscode})
endif()
# ====================================================================================
cmake_minimum_required(VERSION 3.13)

# Placa Pico W (necessário para o Wi-Fi CYW43)
set(PICO_BOARD pico_w CACHE STRING "Board type")

include(pico_sdk_import.cmake)
project(pico_adc_web C CXX ASM)
set(CMAKE_C_STANDARD 11)
pico_sdk_init()

# Credenciais Wi-Fi: passe na linha de comando
#   cmake -DWIFI_SSID="minha_rede" -DWIFI_PASSWORD="minha_senha" ..
# ...ou crie wifi.cmake (ignorado pelo git) com set(WIFI_SSID ...) / set(WIFI_PASSWORD ...)
# (veja wifi.cmake.example). Útil para o botão Compile do VS Code.
if (EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/wifi.cmake)
    include(${CMAKE_CURRENT_SOURCE_DIR}/wifi.cmake)
endif()
set(WIFI_SSID "" CACHE STRING "SSID da rede Wi-Fi")
set(WIFI_PASSWORD "" CACHE STRING "Senha da rede Wi-Fi")
if (WIFI_SSID STREQUAL "")
    message(FATAL_ERROR "Defina -DWIFI_SSID=... e -DWIFI_PASSWORD=... ou crie wifi.cmake (veja wifi.cmake.example)")
endif()

# Converte web/index.html em um header C (index_html.h) a cada build
find_package(Python3 REQUIRED COMPONENTS Interpreter)
set(HTML_SRC ${CMAKE_CURRENT_SOURCE_DIR}/web/index.html)
set(HTML_HDR ${CMAKE_CURRENT_BINARY_DIR}/generated/index_html.h)
add_custom_command(
    OUTPUT ${HTML_HDR}
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/html2h.py ${HTML_SRC} ${HTML_HDR}
    DEPENDS ${HTML_SRC} ${CMAKE_CURRENT_SOURCE_DIR}/tools/html2h.py
    COMMENT "Gerando index_html.h")
add_custom_target(gen_html DEPENDS ${HTML_HDR})

add_executable(pico_adc_web
    src/main.c
    src/acq.c
    src/fft.c
)
add_dependencies(pico_adc_web gen_html)

target_include_directories(pico_adc_web PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}        # lwipopts.h
    ${CMAKE_CURRENT_SOURCE_DIR}/src
    ${CMAKE_CURRENT_BINARY_DIR}/generated
)

target_compile_definitions(pico_adc_web PRIVATE
    WIFI_SSID=\"${WIFI_SSID}\"
    WIFI_PASSWORD=\"${WIFI_PASSWORD}\"
)

target_link_libraries(pico_adc_web
    pico_stdlib
    pico_multicore
    pico_sync
    hardware_adc
    hardware_dma
    hardware_irq
    pico_cyw43_arch_lwip_poll
)

# Saída de texto pela USB (o IP do Pico aparece aqui)
pico_enable_stdio_usb(pico_adc_web 1)
pico_enable_stdio_uart(pico_adc_web 0)

pico_add_extra_outputs(pico_adc_web)
