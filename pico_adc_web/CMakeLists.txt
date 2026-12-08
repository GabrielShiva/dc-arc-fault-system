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

# Placa Pico W (o LED e o regulador passam pelo chip CYW43)
set(PICO_BOARD pico_w CACHE STRING "Board type")

include(pico_sdk_import.cmake)
project(pico_adc_web C CXX ASM)
set(CMAKE_C_STANDARD 11)
pico_sdk_init()

add_executable(pico_adc_web
    src/main.c
    src/acq.c
)

target_include_directories(pico_adc_web PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/src
)

# Buffers maiores na USB serial (padrão: 64 bytes cada).
# EP_BUFSIZE = bytes por transferência USB; o TinyUSB exige RX_BUFSIZE >= EP_BUFSIZE.
target_compile_definitions(pico_adc_web PRIVATE
    CFG_TUD_CDC_TX_BUFSIZE=4096
    CFG_TUD_CDC_EP_BUFSIZE=1024
    CFG_TUD_CDC_RX_BUFSIZE=1024
)

target_link_libraries(pico_adc_web
    pico_stdlib
    hardware_adc
    hardware_dma
    hardware_irq
    pico_cyw43_arch_none
)

# Os quadros saem pela USB serial
pico_enable_stdio_usb(pico_adc_web 1)
pico_enable_stdio_uart(pico_adc_web 0)

pico_add_extra_outputs(pico_adc_web)
