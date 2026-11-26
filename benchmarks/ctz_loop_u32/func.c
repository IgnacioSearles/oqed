#include <stdint.h>

uint32_t ctz_loop_u32(uint32_t x) {
    if (!x)
        return 32;
    uint32_t n = 0;
    while (!(x & 1)) {
        x >>= 1;
        n++;
    }
    return n;
}
