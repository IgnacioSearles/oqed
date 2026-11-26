#include <stdint.h>

uint32_t mul_shift_add_u32(uint32_t a, uint32_t b) {
    uint32_t r = 0;
    while (b) {
        if (b & 1)
            r += a;
        a <<= 1;
        b >>= 1;
    }
    return r;
}
