set(GENERATED_DIR "${CMAKE_CURRENT_BINARY_DIR}/generated")
set(GENERATED_INCLUDE_DIR "${GENERATED_DIR}/include")
set(GENERATED_SRC_DIR "${GENERATED_DIR}/src")

find_program(WAYLAND_SCANNER wayland-scanner REQUIRED)
pkg_get_variable(WAYLAND_PROTOCOLS_DIR wayland-protocols pkgdatadir)

set(XDG_SHELL_PROTOCOL "${WAYLAND_PROTOCOLS_DIR}/stable/xdg-shell/xdg-shell.xml")
set(GENERATED_XDG_SHELL_HEADER "${GENERATED_INCLUDE_DIR}/wayland-xdg-shell.hpp")
set(GENERATED_XDG_SHELL_CODE "${GENERATED_SRC_DIR}/wayland-xdg-shell.c")
set(WLR_DATA_CONTROL_PROTOCOL "${CMAKE_CURRENT_SOURCE_DIR}/protocols/wlr-data-control-unstable-v1.xml")
set(EXT_DATA_CONTROL_PROTOCOL "${CMAKE_CURRENT_SOURCE_DIR}/protocols/ext-data-control-v1.xml")
set(GENERATED_WLR_DATA_CONTROL_HEADER "${GENERATED_INCLUDE_DIR}/wlr-data-control-unstable-v1.hpp")
set(GENERATED_WLR_DATA_CONTROL_CODE "${GENERATED_SRC_DIR}/wlr-data-control-unstable-v1.c")
set(GENERATED_EXT_DATA_CONTROL_HEADER "${GENERATED_INCLUDE_DIR}/ext-data-control-v1.hpp")
set(GENERATED_EXT_DATA_CONTROL_CODE "${GENERATED_SRC_DIR}/ext-data-control-v1.c")

file(MAKE_DIRECTORY
  "${GENERATED_INCLUDE_DIR}"
  "${GENERATED_SRC_DIR}"
)

add_custom_command(
  OUTPUT "${GENERATED_XDG_SHELL_HEADER}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
    --strict
    client-header
    "${XDG_SHELL_PROTOCOL}"
    "${GENERATED_XDG_SHELL_HEADER}"
)
add_custom_command(
  OUTPUT "${GENERATED_XDG_SHELL_CODE}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
  --strict
  private-code
  "${XDG_SHELL_PROTOCOL}"
  "${GENERATED_XDG_SHELL_CODE}"
)
add_custom_command(
  OUTPUT "${GENERATED_WLR_DATA_CONTROL_HEADER}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
  --strict
  client-header
  "${WLR_DATA_CONTROL_PROTOCOL}"
  "${GENERATED_WLR_DATA_CONTROL_HEADER}"
  DEPENDS "${WLR_DATA_CONTROL_PROTOCOL}"
)
add_custom_command(
  OUTPUT "${GENERATED_WLR_DATA_CONTROL_CODE}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
  --strict
  private-code
  "${WLR_DATA_CONTROL_PROTOCOL}"
  "${GENERATED_WLR_DATA_CONTROL_CODE}"
  DEPENDS "${WLR_DATA_CONTROL_PROTOCOL}"
)
add_custom_command(
  OUTPUT "${GENERATED_EXT_DATA_CONTROL_HEADER}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
  --strict
  client-header
  "${EXT_DATA_CONTROL_PROTOCOL}"
  "${GENERATED_EXT_DATA_CONTROL_HEADER}"
  DEPENDS "${EXT_DATA_CONTROL_PROTOCOL}"
)
add_custom_command(
  OUTPUT "${GENERATED_EXT_DATA_CONTROL_CODE}"
  COMMAND "${WAYLAND_SCANNER}"
  ARGS
  --strict
  private-code
  "${EXT_DATA_CONTROL_PROTOCOL}"
  "${GENERATED_EXT_DATA_CONTROL_CODE}"
  DEPENDS "${EXT_DATA_CONTROL_PROTOCOL}"
)
add_custom_target(cbwayland_generatedheaders
  DEPENDS
  "${GENERATED_XDG_SHELL_HEADER}"
  "${GENERATED_WLR_DATA_CONTROL_HEADER}"
  "${GENERATED_EXT_DATA_CONTROL_HEADER}"
)

add_library(cbwayland MODULE
  src/data_control.cpp
  src/fd.cpp
  src/wayland.cpp

  src/objects/buffer.cpp
  src/objects/callback.cpp
  src/objects/data_device.cpp
  src/objects/data_offer.cpp
  src/objects/data_source.cpp
  src/objects/display.cpp
  src/objects/keyboard.cpp
  src/objects/registry.cpp
  src/objects/seat.cpp
  src/objects/shm.cpp
  src/objects/shm_pool.cpp
  src/objects/surface.cpp
  src/objects/xdg_surface.cpp
  src/objects/xdg_toplevel.cpp
  src/objects/xdg_wm_base.cpp

  "${GENERATED_XDG_SHELL_CODE}"
  "${GENERATED_WLR_DATA_CONTROL_CODE}"
  "${GENERATED_EXT_DATA_CONTROL_CODE}"
)
add_dependencies(cbwayland cbwayland_generatedheaders)

enable_lto(cbwayland)

target_link_libraries(cbwayland
  ${WAYLAND_CLIENT_LIBRARIES}
  gui
)
target_include_directories(cbwayland PRIVATE
  ${WAYLAND_CLIENT_INCLUDE_DIRS}
  ${GENERATED_INCLUDE_DIR}
)

install(TARGETS cbwayland LIBRARY DESTINATION ${CMAKE_INSTALL_LIBDIR})
