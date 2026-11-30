#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "ViolinDpuFlipCore.h"

struct Fake {
    uint32_t regs[0x19000/4];
    uint64_t staged;
    unsigned phase, writes, delays;
    bool no_ack, no_vsync, wrong_base;
};
static uint32_t rd(void *ctx, uint32_t off) {
    struct Fake *f = ctx;
    assert(off < sizeof(f->regs) && !(off & 3));
    return f->regs[off/4];
}
static void wr(void *ctx, uint32_t off, uint32_t value) {
    struct Fake *f = ctx;
    ++f->writes;
    if (off == 0x724) {
        f->regs[0x748/4] &= ~value;
        if (value == 1) { assert(f->phase == 1); f->phase = 2; }
    } else if (off == 0x13034) {
        f->staged = (f->staged & 0xffffffff00000000ULL) | value;
    } else if (off == 0x13038) {
        f->staged = (f->staged & 0xffffffffULL) | ((uint64_t)value << 32);
    } else {
        assert(off == 0x304 || off == 0x308);
        f->regs[off/4] = value;
    }
}
static void delay(void *ctx) {
    struct Fake *f = ctx;
    ++f->delays;
    if (f->regs[0x308/4] & 1) {
        if (f->no_ack) return;
        f->phase = 1;
        f->regs[0x308/4] = 0;
        f->regs[0x748/4] |= 0x21;
        if (!f->wrong_base) {
            f->regs[0x13034/4] = (uint32_t)f->staged;
            f->regs[0x13038/4] = (uint32_t)(f->staged >> 32);
        }
    } else if (f->phase == 2 && !f->no_vsync) {
        f->regs[0x748/4] |= 1;
    }
}
static void reset(struct Fake *f) {
    memset(f, 0, sizeof(*f));
    f->regs[0x300/4] = 1 << 9;
    f->regs[0x30c/4] = 0x821;
    f->regs[0x130dc/4] = 2;
    f->regs[0x13000/4] = 0x1f017e;
    f->regs[0x13084/4] = 8;
    f->regs[0x1304c/4] = 12800;
    f->regs[0x18004/4] = 0x8580c80;
    f->regs[0x13034/4] = 0x29bff000;
    f->regs[0x748/4] = 0x21; /* Stale events must not satisfy a new flip. */
}
static bool init(struct Fake *f, struct ViolinDpuFlip *s, uint64_t back) {
    struct ViolinDpuIo io = {f, rd, wr, delay};
    return violin_dpu_flip_init(s, io, 0x29bff000, back, 27340800, 12800);
}
int main(void) {
    uint32_t pixels[4][10];
    for (unsigned y=0; y<4; ++y)
        for (unsigned x=0; x<10; ++x) pixels[y][x] = 0x12345678;
    violin_dpu_blank_band(pixels, sizeof(pixels[0]), 8, 1, 2);
    for (unsigned y=0; y<4; ++y)
        for (unsigned x=0; x<10; ++x)
            assert(pixels[y][x] == ((y>=1 && y<3 && x<8) ? 0xff000000U : 0x12345678U));
    struct Fake f;
    struct ViolinDpuFlip s;
    reset(&f); assert(init(&f, &s, 0x109000000ULL));
    assert(f.writes == 0 && s.front == 0);
    assert(violin_dpu_flip_commit(&s) && s.front == 1 && !s.fault);
    assert(f.delays >= 2 && violin_dpu_base(s.io) == s.pa[1]);
    assert(violin_dpu_flip_commit(&s) && s.front == 0);
    reset(&f); assert(!init(&f, &s, 0x29c00000) && f.writes == 0);
    reset(&f); assert(!init(&f, &s, 1ULL << 40) && f.writes == 0);
    reset(&f); assert(!init(&f, &s, (1ULL << 40)-0x4000) && f.writes == 0);
    reset(&f); assert(!init(&f, &s, 0x109000001ULL) && f.writes == 0);
    reset(&f); f.regs[0x130dc/4] = 1;
    assert(!init(&f, &s, 0x109000000ULL) && f.writes == 0);
    reset(&f); f.regs[0x30c/4] = 0;
    assert(!init(&f, &s, 0x109000000ULL) && f.writes == 0);
    reset(&f); assert(init(&f, &s, 0x109000000ULL));
    f.regs[0x13034/4] += 0x1000; /* Another owner changed scanout. */
    assert(!violin_dpu_flip_commit(&s) && s.fault && f.writes == 0);
    for (unsigned kind=0; kind<3; ++kind) {
        reset(&f); assert(init(&f, &s, 0x109000000ULL));
        f.no_ack = kind == 0; f.no_vsync = kind == 1; f.wrong_base = kind == 2;
        assert(!violin_dpu_flip_commit(&s) && s.fault && s.front == 0);
        unsigned writes = f.writes;
        assert(!violin_dpu_flip_commit(&s) && f.writes == writes);
    }
    puts("PASS: DPU flip range, mode, stale events, active bank, second vblank, timeout quarantine");
}
