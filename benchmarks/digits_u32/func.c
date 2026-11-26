#include <stdint.h>

uint32_t digits_u32(uint32_t x) {
    uint32_t n = 1;
    while (x >= 10) {
        x /= 10;
        n++;
    }
    return n;
}
