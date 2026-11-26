#include <stdint.h>

uint32_t parity_loop_u32(uint32_t x) {
    uint32_t p = 0;
    while (x) {
        p ^= 1;
        x &= x - 1;
    }
    return p;
}
