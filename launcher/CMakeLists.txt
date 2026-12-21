cmake_minimum_required(VERSION 3.16)
project(promptdeck_launcher LANGUAGES CXX)

if(NOT UNIX)
    message(FATAL_ERROR "promptdeck-launcher currently supports POSIX platforms only")
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(PROMPTDECK_DEFAULT_CLI "" CACHE STRING "Absolute path to the fallback Python promptdeck CLI")

add_executable(promptdeck-launcher main.cpp)

target_compile_options(promptdeck-launcher PRIVATE
    -Wall
    -Wextra
    -Wpedantic
    -Wconversion
    -Wshadow
)

if(PROMPTDECK_DEFAULT_CLI)
    target_compile_definitions(promptdeck-launcher PRIVATE
        PROMPTDECK_DEFAULT_CLI="${PROMPTDECK_DEFAULT_CLI}"
    )
endif()

include(GNUInstallDirs)
install(TARGETS promptdeck-launcher RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
