cmake_minimum_required(VERSION 3.10)
project(smartlinux.ihusky02 NONE)

set(APP_NAME smartlinux)
set(FULL_APP_NAME smartlinux.ihusky02)
set(DESKTOP_FILE_NAME "${APP_NAME}.desktop")

set(CLICK_ARCH "$ENV{ARCH}" CACHE STRING "Click architecture")
if(NOT CLICK_ARCH)
    set(CLICK_ARCH "all")
endif()

set(CLICK_FRAMEWORK "$ENV{CLICK_FRAMEWORK}" CACHE STRING "Click framework")
if(NOT CLICK_FRAMEWORK)
    set(CLICK_FRAMEWORK "ubuntu-touch-24.04-1.x")
endif()

configure_file(manifest.json.in ${CMAKE_CURRENT_BINARY_DIR}/manifest.json @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/manifest.json DESTINATION .)

configure_file(${APP_NAME}.desktop.in ${CMAKE_CURRENT_BINARY_DIR}/${DESKTOP_FILE_NAME} @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/${DESKTOP_FILE_NAME} DESTINATION .)

install(FILES ${APP_NAME}.apparmor DESTINATION .)
install(FILES README.md DESTINATION .)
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
