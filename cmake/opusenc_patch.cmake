# the file must hash as 0.3 or as patched, so a second run on the same sources changes nothing
file(READ src/resample.c text)
string(REPLACE "\r\n" "\n" text "${text}") # file(WRITE) makes CRLF on windows
string(SHA256 got "${text}")
if(got STREQUAL 1de698d207879d46c50f537ab2f4ae28c10530ccb33f98aca5a87e14ce8f03ba)
    # speex uses a full sinc table only when it is smaller than the interpolated one. 44.1 kHz to 48 kHz needs
    # 15360 floats for it, and interpolating took half of the opus export of a 44.1 kHz segment
    string(REPLACE
        "   use_direct = st->filt_len*st->den_rate <= st->filt_len*st->oversample+8\n"
        "   use_direct = (st->filt_len*st->den_rate <= st->filt_len*st->oversample+8 || st->filt_len*st->den_rate <= 65536)\n"
        text "${text}")
    file(WRITE src/resample.c "${text}")
    string(SHA256 got "${text}")
endif()
if(NOT got STREQUAL 1162a44986aaa8d03a7213133b407c55aa706e63b36d9dd27b89a20512886986)
    message(FATAL_ERROR "resample.c is not what the patch expects: ${got}")
endif()
