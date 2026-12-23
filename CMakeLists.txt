cmake_minimum_required(VERSION 3.28)
project(pydub2 C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
set(CMAKE_C_VISIBILITY_PRESET hidden)
set(CMAKE_CXX_VISIBILITY_PRESET hidden)
set(CMAKE_VISIBILITY_INLINES_HIDDEN ON)
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()
if(NOT MSVC)
    set(CMAKE_C_FLAGS_RELEASE "-O2 -DNDEBUG -fstack-protector-strong -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=2")
    set(CMAKE_CXX_FLAGS_RELEASE "-O2 -DNDEBUG -fstack-protector-strong -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=2")
else()
    # static runtime for this and every fetched lib (old subprojects need the policy), so the wheel needs no vc redistributable
    set(CMAKE_POLICY_DEFAULT_CMP0091 NEW)
    set(CMAKE_MSVC_RUNTIME_LIBRARY MultiThreaded)
    add_compile_options(/guard:cf)
    add_link_options(/GUARD:CF)
endif()

# vorbis 1.3.7 still asks for cmake 2.8
set(CMAKE_POLICY_VERSION_MINIMUM 3.5)
set(BUILD_SHARED_LIBS OFF)
set(BUILD_TESTING OFF)
set(INSTALL_DOCS OFF)
set(BUILD_PROGRAMS OFF)
set(BUILD_EXAMPLES OFF)
set(BUILD_DOCS OFF)
set(BUILD_CXXLIBS OFF)
set(INSTALL_MANPAGES OFF)
set(WITH_OGG OFF)
set(LIBSAMPLERATE_EXAMPLES OFF)

# build against the codec libraries installed on the system, nothing is downloaded
option(PYDUB2_SYSTEM_LIBS "Use the system codec libraries found with pkg-config" OFF)

if(PYDUB2_SYSTEM_LIBS)
    find_package(PkgConfig REQUIRED)
    # the oldest versions the tests were run with
    pkg_check_modules(codecs REQUIRED IMPORTED_TARGET ogg>=1.3.5 flac>=1.4.3 vorbis>=1.3.7 vorbisenc>=1.3.7
        opus>=1.4 opusfile>=0.12 libopusenc>=0.2.1 samplerate>=0.2.2)
    set(codec_libs PkgConfig::codecs)
else()
    include(FetchContent)
    set(xiph https://downloads.xiph.org/releases)
    FetchContent_Declare(ogg EXCLUDE_FROM_ALL OVERRIDE_FIND_PACKAGE
        URL ${xiph}/ogg/libogg-1.3.6.tar.gz
        URL_HASH SHA256=83e6704730683d004d20e21b8f7f55dcb3383cdf84c0daedf30bde175f774638)
    FetchContent_Declare(vorbis EXCLUDE_FROM_ALL
        PATCH_COMMAND ${CMAKE_COMMAND} -P ${CMAKE_CURRENT_LIST_DIR}/cmake/vorbis_patch.cmake
        URL ${xiph}/vorbis/libvorbis-1.3.7.tar.gz
        URL_HASH SHA256=0e982409a9c3fc82ee06e08205b1355e5c6aa4c36bca58146ef399621b0ce5ab)
    FetchContent_Declare(flac EXCLUDE_FROM_ALL
        URL ${xiph}/flac/flac-1.5.0.tar.xz
        URL_HASH SHA256=f2c1c76592a82ffff8413ba3c4a1299b6c7ab06c734dee03fd88630485c2b920)
    FetchContent_Declare(opus EXCLUDE_FROM_ALL
        URL ${xiph}/opus/opus-1.6.1.tar.gz
        URL_HASH SHA256=6ffcb593207be92584df15b32466ed64bbec99109f007c82205f0194572411a1)
    FetchContent_Declare(opusfile
        PATCH_COMMAND ${CMAKE_COMMAND} -P ${CMAKE_CURRENT_LIST_DIR}/cmake/opusfile_patch.cmake
        URL ${xiph}/opus/opusfile-0.12.tar.gz
        URL_HASH SHA256=118d8601c12dd6a44f52423e68ca9083cc9f2bfe72da7a8c1acb22a80ae3550b)
    FetchContent_Declare(opusenc
        PATCH_COMMAND ${CMAKE_COMMAND} -P ${CMAKE_CURRENT_LIST_DIR}/cmake/opusenc_patch.cmake
        URL ${xiph}/opus/libopusenc-0.3.tar.gz
        URL_HASH SHA256=f616d3aff9b2034547894ccb8ab56c36cf1a4acb0d922c5d7119f97bbe58642c)
    FetchContent_Declare(samplerate EXCLUDE_FROM_ALL
        URL https://github.com/libsndfile/libsamplerate/releases/download/0.2.2/libsamplerate-0.2.2.tar.xz
        URL_HASH SHA256=3258da280511d24b49d6b08615bbe824d0cacc9842b0e4caf11c52cf2b043893)
    # on windows arm64 opus probes for neon by running 32 bit arm opcodes, that is an illegal instruction and a crash in threads
    if(MSVC AND CMAKE_SYSTEM_PROCESSOR MATCHES "ARM64")
        set(OPUS_DISABLE_INTRINSICS ON CACHE BOOL "")
    endif()
    # gcc for 32 bit arm builds the neon files of opus without -mfpu=neon and stops there
    if(CMAKE_SYSTEM_PROCESSOR MATCHES "^armv[67]")
        set(OPUS_DISABLE_INTRINSICS ON CACHE BOOL "")
    endif()
    # opus picks its own runtime and takes the dll one unless told, 32 bit Windows then fails to link
    set(OPUS_STATIC_RUNTIME ON CACHE BOOL "")
    # resample.cpp only uses SRC_SINC_MEDIUM_QUALITY, the best converter alone is 1.4 MB of tables
    set(LIBSAMPLERATE_ENABLE_SINC_BEST_CONVERTER OFF CACHE BOOL "")
    set(LIBSAMPLERATE_ENABLE_SINC_FAST_CONVERTER OFF CACHE BOOL "")
    FetchContent_MakeAvailable(ogg vorbis flac opus opusfile opusenc samplerate)

    # opusfile and libopusenc only ship autotools, so build their few files here
    add_library(opusfile STATIC
        ${opusfile_SOURCE_DIR}/src/info.c
        ${opusfile_SOURCE_DIR}/src/internal.c
        ${opusfile_SOURCE_DIR}/src/opusfile.c
        ${opusfile_SOURCE_DIR}/src/stream.c)
    target_include_directories(opusfile PUBLIC ${opusfile_SOURCE_DIR}/include)
    target_link_libraries(opusfile PUBLIC Ogg::ogg Opus::opus)

    add_library(opusenc STATIC
        ${opusenc_SOURCE_DIR}/src/ogg_packer.c
        ${opusenc_SOURCE_DIR}/src/opus_header.c
        ${opusenc_SOURCE_DIR}/src/opusenc.c
        ${opusenc_SOURCE_DIR}/src/picture.c
        ${opusenc_SOURCE_DIR}/src/resample.c
        ${opusenc_SOURCE_DIR}/src/unicode_support.c)
    target_include_directories(opusenc PUBLIC ${opusenc_SOURCE_DIR}/include)
    target_compile_definitions(opusenc PRIVATE OUTSIDE_SPEEX RANDOM_PREFIX=libopusenc
        PACKAGE_NAME="libopusenc" PACKAGE_VERSION="0.3")
    target_link_libraries(opusenc PUBLIC Opus::opus)
    # libopusenc has an sse resampler only, this adds the neon one
    if(NOT MSVC AND CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64")
        target_compile_definitions(opusenc PRIVATE USE_NEON)
        target_include_directories(opusenc PRIVATE ${CMAKE_CURRENT_LIST_DIR}/cmake)
    endif()

    set(codec_libs FLAC::FLAC vorbisenc vorbis opusfile opusenc SampleRate::samplerate)
endif()

add_library(ebur128 STATIC src/third_party/ebur128.c)
target_include_directories(ebur128 PUBLIC src/third_party PRIVATE src/third_party/queue)
target_compile_definitions(ebur128 PRIVATE _USE_MATH_DEFINES) # M_PI on msvc
# without it stb_vorbis falls back to a float M_PI on msvc and its tables come out a little different
set_source_files_properties(src/third_party/stb_vorbis.c PROPERTIES COMPILE_DEFINITIONS _USE_MATH_DEFINES)
if(MSVC AND CMAKE_SYSTEM_PROCESSOR MATCHES "ARM64")
    target_compile_options(ebur128 PRIVATE /std:clatest) # #warning on arm64
endif()

find_package(Python 3.9 COMPONENTS Interpreter Development.Module REQUIRED)
execute_process(COMMAND ${Python_EXECUTABLE} -m nanobind --cmake_dir
    OUTPUT_VARIABLE nanobind_ROOT OUTPUT_STRIP_TRAILING_WHITESPACE)
find_package(nanobind CONFIG REQUIRED)

nanobind_add_module(_pydub2 NB_STATIC FREE_THREADED
    src/bind.cpp src/pcm.cpp src/silence.cpp src/decode.cpp src/encode.cpp
    src/resample.cpp src/stretch.cpp src/loudness.cpp src/vad.cpp src/mf.cpp src/third_party/stb_vorbis.c)
if(MSVC)
    target_compile_options(_pydub2 PRIVATE /W4)
else()
    target_compile_options(_pydub2 PRIVATE -Wall -Wextra)
endif()
target_link_libraries(_pydub2 PRIVATE ${codec_libs} ebur128)
# 32 bit Linux opens no file over 2 GB without it
target_compile_definitions(_pydub2 PRIVATE _FILE_OFFSET_BITS=64)
# m4a, aac and caf are read with the decoders macOS has, m4a and aac with the ones Windows has
if(APPLE)
    target_link_libraries(_pydub2 PRIVATE "-framework AudioToolbox" "-framework CoreFoundation")
elseif(WIN32)
    target_link_libraries(_pydub2 PRIVATE mfplat mfreadwrite mfuuid ole32)
    # loaded on first use, so pydub2 imports on Windows without Media Foundation
    target_link_libraries(_pydub2 PRIVATE delayimp)
    target_link_options(_pydub2 PRIVATE /DELAYLOAD:mfplat.dll /DELAYLOAD:mfreadwrite.dll)
endif()
# nanobind builds for size, the sample loops need the vectoriser
# audioop does not fuse the two products in tomono, so neither do we
if(MSVC)
    set_source_files_properties(src/pcm.cpp PROPERTIES COMPILE_OPTIONS "/O2;/fp:strict")
    set_source_files_properties(src/decode.cpp src/vad.cpp PROPERTIES COMPILE_OPTIONS /O2)
    # /Ot takes back the /Os of nanobind, with that 32 bit x86 sums some floats with more digits and a few samples are 1 off
    set_source_files_properties(src/stretch.cpp PROPERTIES COMPILE_OPTIONS "/O2;/Ot")
else()
    set_source_files_properties(src/vad.cpp PROPERTIES COMPILE_OPTIONS -O3)
    set_source_files_properties(src/pcm.cpp PROPERTIES COMPILE_OPTIONS "-O3;-ffp-contract=off")
    # arm64 compilers fuse multiply and add, without that stretch, loudness and ogg vorbis give the same numbers as on x86_64
    set_source_files_properties(src/stretch.cpp src/loudness.cpp src/third_party/stb_vorbis.c PROPERTIES COMPILE_OPTIONS -ffp-contract=off)
    target_compile_options(ebur128 PRIVATE -ffp-contract=off)
    # not on 32 bit x86, where floats come out a little different at each level. clang makes the search in stretch slower at -O3
    if(CMAKE_SIZEOF_VOID_P EQUAL 8)
        if(CMAKE_CXX_COMPILER_ID STREQUAL GNU)
            set_source_files_properties(src/stretch.cpp PROPERTIES COMPILE_OPTIONS "-O3;-ffp-contract=off")
        endif()
        # gcc on arm64 fuses other sums in the mp3 decoder at -O3
        if(APPLE OR CMAKE_SYSTEM_PROCESSOR STREQUAL x86_64)
            set_source_files_properties(src/decode.cpp PROPERTIES COMPILE_OPTIONS -O3)
        endif()
    endif()
endif()
if(UNIX AND NOT APPLE AND NOT EMSCRIPTEN)
    target_link_options(_pydub2 PRIVATE -Wl,--exclude-libs,ALL)
endif()

install(TARGETS _pydub2 LIBRARY DESTINATION . COMPONENT python)
# made with python -m nanobind.stubgen -m _pydub2, CI checks that it is current
install(FILES _pydub2.pyi DESTINATION . COMPONENT python)
