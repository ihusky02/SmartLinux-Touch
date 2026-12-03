cmake_minimum_required(VERSION 3.10)
project(mobilesmartlinux NONE)

set(APP_NAME mobilesmartlinux)
set(FULL_APP_NAME mobilesmartlinux.stanislaw)
set(APP_VERSION "1.0.0" CACHE STRING "Application version")
set(DESKTOP_FILE_NAME "${APP_NAME}.desktop")

set(CLICK_ARCH "$ENV{ARCH}" CACHE STRING "Click architecture")
if(NOT CLICK_ARCH)
    set(CLICK_ARCH "arm64")
endif()

set(CLICK_FRAMEWORK "$ENV{CLICK_FRAMEWORK}" CACHE STRING "Click framework")
if(NOT CLICK_FRAMEWORK)
    set(CLICK_FRAMEWORK "ubuntu-touch-24.04-1.x")
endif()

set(APPARMOR_POLICY "$ENV{APPARMOR_POLICY}" CACHE STRING "AppArmor policy version")
if(NOT APPARMOR_POLICY)
    if(CLICK_FRAMEWORK MATCHES "20\\.04")
        set(APPARMOR_POLICY "20.04")
    else()
        set(APPARMOR_POLICY "24.04")
    endif()
endif()

configure_file(manifest.json.in ${CMAKE_CURRENT_BINARY_DIR}/manifest.json @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/manifest.json DESTINATION .)

configure_file(${APP_NAME}.desktop.in ${CMAKE_CURRENT_BINARY_DIR}/${DESKTOP_FILE_NAME} @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/${DESKTOP_FILE_NAME} DESTINATION .)

configure_file(${APP_NAME}.apparmor ${CMAKE_CURRENT_BINARY_DIR}/${APP_NAME}.apparmor @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/${APP_NAME}.apparmor DESTINATION .)

install(FILES README.md LICENSE DESTINATION .)
install(PROGRAMS bin/smartlinux-touch DESTINATION bin)
install(PROGRAMS scripts/install_ut_phone.sh DESTINATION scripts)
install(DIRECTORY assets qml DESTINATION .)
install(
    DIRECTORY backend
    DESTINATION .
    PATTERN "__pycache__" EXCLUDE
    PATTERN "*.pyc" EXCLUDE
    PATTERN "*.pyo" EXCLUDE
)
