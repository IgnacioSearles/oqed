#include <stdint.h>

uint32_t gcd_binary_u32(uint32_t a, uint32_t b) {
    if (!a)
        return b;
    if (!b)
        return a;
    uint32_t s = 0;
    while (!((a | b) & 1)) {
        a >>= 1;
        b >>= 1;
        s++;
    }
    while (!(a & 1))
        a >>= 1;
    do {
        while (!(b & 1))
            b >>= 1;
        if (a > b) {
            uint32_t t = a;
            a = b;
            b = t;
        }
        b -= a;
    } while (b);
    return a << s;
}
