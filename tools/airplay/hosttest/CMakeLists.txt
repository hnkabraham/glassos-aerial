# Builds the screen-mirroring library (vendored UxPlay and libplist, unmodified) for this computer, with
# AddressSanitizer and UndefinedBehaviorSanitizer, around the small server in server.c. See README.md; run.sh drives it.
#
# The source lists and definitions follow airplay/src/main/cpp/CMakeLists.txt: a file added there is needed here too.
cmake_minimum_required(VERSION 3.22.1)
project(airplay_hosttest C)

# RelWithDebInfo as in the app: -O2 -g -DNDEBUG, so the library's asserts are compiled out here too.
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE RelWithDebInfo CACHE STRING "" FORCE)
endif()
set(CMAKE_C_STANDARD 17)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

set(AIRPLAY_CPP "${CMAKE_CURRENT_SOURCE_DIR}/../../../airplay/src/main/cpp")
set(UXPLAY_LIB "${AIRPLAY_CPP}/third_party/UxPlay/lib")
set(PLIST_SRC "${AIRPLAY_CPP}/third_party/libplist/src")
set(PLIST_CNARY "${AIRPLAY_CPP}/third_party/libplist/libcnary")

# The host's OpenSSL 3 (Homebrew's 3.5, the app's version, or Ubuntu's libssl-dev).
if(APPLE AND NOT OPENSSL_ROOT_DIR)
    foreach(dir /opt/homebrew/opt/openssl@3.5 /usr/local/opt/openssl@3.5 /opt/homebrew/opt/openssl@3
                /usr/local/opt/openssl@3)
        if(EXISTS "${dir}/include/openssl/evp.h")
            set(OPENSSL_ROOT_DIR "${dir}")
            break()
        endif()
    endforeach()
endif()
find_package(OpenSSL 3 REQUIRED COMPONENTS Crypto)
find_package(Threads REQUIRED)

# UBSan reports and goes on, as the TV would (hosttest.py fails the case for any report); ASan stops the server.
option(SANITIZE "Build with AddressSanitizer and UndefinedBehaviorSanitizer" ON)
if(SANITIZE)
    add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer)
    add_link_options(-fsanitize=address,undefined)
endif()
# Checks that would report every ordinary session, off for the files concerned only.
function(ordinary_use_reports target checks)
    if(SANITIZE)
        target_compile_options(${target} PRIVATE "-fno-sanitize=${checks}")
    endif()
endfunction()

# macOS calls sprintf deprecated
add_compile_options(-Wno-deprecated-declarations)

add_library(plist STATIC
    ${PLIST_SRC}/base64.c
    ${PLIST_SRC}/bplist.c
    ${PLIST_SRC}/bytearray.c
    ${PLIST_SRC}/hashtable.c
    ${PLIST_SRC}/jplist.c
    ${PLIST_SRC}/jsmn.c
    ${PLIST_SRC}/oplist.c
    ${PLIST_SRC}/out-default.c
    ${PLIST_SRC}/out-limd.c
    ${PLIST_SRC}/out-plutil.c
    ${PLIST_SRC}/plist.c
    ${PLIST_SRC}/ptrarray.c
    ${PLIST_SRC}/time64.c
    ${PLIST_SRC}/xplist.c
    ${PLIST_CNARY}/node.c
    ${PLIST_CNARY}/node_list.c
)
target_include_directories(plist
    PUBLIC "${AIRPLAY_CPP}/third_party/libplist/include"
    PRIVATE ${PLIST_SRC} ${PLIST_CNARY}/include
)
target_compile_definitions(plist PRIVATE _GNU_SOURCE HAVE_STRNDUP PACKAGE_VERSION="hosttest")

add_library(llhttp STATIC
    ${UXPLAY_LIB}/llhttp/api.c
    ${UXPLAY_LIB}/llhttp/http.c
    ${UXPLAY_LIB}/llhttp/llhttp.c
)
target_include_directories(llhttp PUBLIC ${UXPLAY_LIB}/llhttp)
ordinary_use_reports(llhttp builtin)   # counts the zero bits of 0 in its NEON code, and relies on ARM's answer

add_library(playfair STATIC
    ${UXPLAY_LIB}/playfair/hand_garble.c
    ${UXPLAY_LIB}/playfair/modified_md5.c
    ${UXPLAY_LIB}/playfair/omg_hax.c
    ${UXPLAY_LIB}/playfair/playfair.c
    ${UXPLAY_LIB}/playfair/sap_hash.c
)
target_include_directories(playfair PUBLIC ${UXPLAY_LIB}/playfair)
ordinary_use_reports(playfair signed-integer-overflow,shift)   # its scrambling lets ints overflow

# UxPlay without dnssd.c, as in the app; server.c has stand-ins for the shim and the JNI callbacks.
add_executable(hosttest_server
    server.c
    ${UXPLAY_LIB}/airplay_video.c
    ${UXPLAY_LIB}/byteutils.c
    ${UXPLAY_LIB}/compat.c
    ${UXPLAY_LIB}/crypto.c
    ${UXPLAY_LIB}/fairplay_playfair.c
    ${UXPLAY_LIB}/http_request.c
    ${UXPLAY_LIB}/http_response.c
    ${UXPLAY_LIB}/httpd.c
    ${UXPLAY_LIB}/logger.c
    ${UXPLAY_LIB}/mirror_buffer.c
    ${UXPLAY_LIB}/netutils.c
    ${UXPLAY_LIB}/pairing.c
    ${UXPLAY_LIB}/raop.c
    ${UXPLAY_LIB}/raop_buffer.c
    ${UXPLAY_LIB}/raop_ntp.c
    ${UXPLAY_LIB}/raop_rtp.c
    ${UXPLAY_LIB}/raop_rtp_mirror.c
    ${UXPLAY_LIB}/srp.c
    ${UXPLAY_LIB}/utils.c
)
target_include_directories(hosttest_server PRIVATE ${UXPLAY_LIB})
target_compile_definitions(hosttest_server PRIVATE
    __STDC_CONSTANT_MACROS
    PLIST_210
    TARGET_RT_LITTLE_ENDIAN=1
)
# The library always listens on every interface. netutils.c has its only bind(): sent through server.c, which binds to
# loopback instead, the test is never reachable from the network and the library's source stays as it is.
set_source_files_properties(${UXPLAY_LIB}/netutils.c PROPERTIES COMPILE_DEFINITIONS "bind=hosttest_bind")
if(SANITIZE)
    # it reads integers at any address, as the packets have them
    set_source_files_properties(${UXPLAY_LIB}/byteutils.c PROPERTIES COMPILE_OPTIONS "-fno-sanitize=alignment")
endif()
target_link_libraries(hosttest_server PRIVATE llhttp playfair plist OpenSSL::Crypto Threads::Threads m)
