// mf.cpp: m4a and aac through Media Foundation on Windows
#pragma once
#include <cstddef>
#include <cstdint>

namespace pydub2 {

// the file or memory decode.cpp opened, read through these
struct MfIo {
    void *u;
    size_t (*read)(void *u, void *out, size_t n);
    bool (*seek)(void *u, uint64_t at);
    uint64_t len;
};

struct MfReader;
// throw std::runtime_error for what Media Foundation cannot read
MfReader *mf_open(const MfIo &io, bool adts);
// skip frames at the start, then len frames (0 for up to the end). The times in the file count from the frame shift on,
// with counted they are no frame numbers at all and a seek decodes from the start
void mf_trim(MfReader *d, uint64_t skip, uint64_t len, uint64_t shift, bool counted);
void mf_info(const MfReader *d, int *rate, size_t *channels, size_t *width, uint64_t *frames);
size_t mf_read(MfReader *d, char *out, size_t n);
void mf_seek(MfReader *d, uint64_t frame);
void mf_close(MfReader *d);

}
