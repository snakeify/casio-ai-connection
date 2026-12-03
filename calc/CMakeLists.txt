# CalcIA add-in for the Graph 35+E II (fx-9860G family).
# Build with:  fxsdk build-fx     (output: CalcIA.g1a)

cmake_minimum_required(VERSION 3.15)
project(CalcIA)

include(GenerateG1A)
include(Fxconv)
find_package(Gint 2.10 REQUIRED)

set(SOURCES
  src/main.c
)
# Zoom levels (tools/make_fonts.py draws them)
set(ASSETS_fx
  assets-fx/font4x6.png
  assets-fx/font3x5.png
)
fxconv_declare_assets(${ASSETS_fx} WITH_METADATA)

add_executable(calcia ${SOURCES} ${ASSETS_fx})
target_compile_options(calcia PRIVATE -Wall -Wextra -Os -g -flto)
target_link_libraries(calcia Gint::Gint)

if("${FXSDK_PLATFORM_LONG}" STREQUAL fx9860G)
  generate_g1a(TARGET calcia OUTPUT "CalcIA.g1a"
    NAME "CalcIA" ICON assets-fx/icon.png)
else()
  message(FATAL_ERROR "CalcIA targets the Graph 35+E II: use fxsdk build-fx")
endif()
