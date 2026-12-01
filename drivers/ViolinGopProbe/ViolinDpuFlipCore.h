/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef VIOLIN_DPU_FLIP_CORE_H
#define VIOLIN_DPU_FLIP_CORE_H
#include <stdint.h>
#include <stdbool.h>

/* O1 offsets: running FDT + MiCode dpu_hw_{rdma,ctl,intr}_ops and hw_reg.
 * No timing, panel, clock, reset, SMMU or interrupt-enable programming here.
 * The caller inherits the active GOP buffer and owns a pinned contiguous back
 * buffer. Unused-looking addresses in the logo reservation are not allocations.
 */
struct ViolinDpuIo {
    void *ctx;
    uint32_t (*read)(void *, uint32_t);
    void (*write)(void *, uint32_t, uint32_t);
    void (*delay)(void *);
};
struct ViolinDpuFlip {
    struct ViolinDpuIo io;
    uint64_t pa[2];
    unsigned front;
    bool fault;
};

/* The caller validates full-frame geometry and assigns disjoint worker bands. */
static inline void violin_dpu_blank_band(void *dst, uint64_t stride, uint32_t width,
                                         uint32_t y_start, uint32_t y_count)
{
    for (uint32_t y = y_start; y < y_start+y_count; ++y) {
        volatile uint32_t *row = (volatile uint32_t *)((uint8_t *)dst + y*stride);
        for (uint32_t x = 0; x < width; ++x) row[x] = 0xff000000U;
    }
}

static inline uint64_t violin_dpu_base(struct ViolinDpuIo io)
{
    return (uint64_t)io.read(io.ctx, 0x13034) |
           ((uint64_t)(io.read(io.ctx, 0x13038) & 0xfffU) << 32);
}

static inline bool violin_dpu_flip_init(struct ViolinDpuFlip *s,
                                        struct ViolinDpuIo io, uint64_t front,
                                        uint64_t back, uint64_t bytes, uint32_t stride)
{
    const uint64_t min = 0x24200000ULL, end = 0x34200000ULL;
    const uint64_t limit = 1ULL << 40;
    if (bytes == 0 || front < min || front >= end || bytes > end-front ||
        back < 0x100000000ULL || back >= limit || bytes > limit-back ||
        (front & 0xfffU) || (back & 0x3fffU) || stride != 12800 || bytes != 27340800)
        return false;
    /* Only the already established, linear, VSYNC-updated RCH9 boot path.
     * SHADOW_READ=0: address reads must report the active register bank.
     */
    if ((io.read(io.ctx, 0x300) & 0x3ffU) != (1U << 9) ||
        (io.read(io.ctx, 0x30c) & 1U) != 1U ||
        (io.read(io.ctx, 0x130dc) & 7U) != 2U ||
        (io.read(io.ctx, 0x13000) & 0xc00001U) != 0U ||
        (io.read(io.ctx, 0x13084) & 0xffU) != 8U ||
        (io.read(io.ctx, 0x1304c) & 0xffffU) != stride ||
        (io.read(io.ctx, 0x18004) != 0x08580c80U) ||
        (io.read(io.ctx, 0x308) & 9U) || violin_dpu_base(io) != front)
        return false;
    s->io = io; s->pa[0] = front; s->pa[1] = back;
    s->front = 0; s->fault = false;
    return true;
}

/* Called only after all copy workers have completed their store barriers.
 * A failed acknowledgement quarantines BOTH buffers until reboot. Never
 * reuse the old front based on a timeout or just a programmed address read.
 */
static inline bool violin_dpu_flip_commit(struct ViolinDpuFlip *s)
{
    if (s->fault) return false;
    struct ViolinDpuIo io = s->io;
    const unsigned next = s->front ^ 1U;
    const uint64_t target = s->pa[next];
    if ((io.read(io.ctx, 0x308) & 9U) || violin_dpu_base(io) != s->pa[s->front]) {
        s->fault = true; return false;
    }
    /* Clear only our CFG_RDY_CLR and VSYNC latches, without enabling IRQs.
     * Official intr_status_clear writes W1C status at intr+0x24; raw is +0x48.
     */
    io.write(io.ctx, 0x724, 0x21U);
    io.write(io.ctx, 0x13034, (uint32_t)target);
    io.write(io.ctx, 0x13038, (uint32_t)(target >> 32));
    io.write(io.ctx, 0x304, io.read(io.ctx, 0x304) | 1U);
    io.write(io.ctx, 0x308, io.read(io.ctx, 0x308) | 1U);
    bool latched = false;
    for (unsigned i = 0; i < 10000; ++i) {
        if ((io.read(io.ctx, 0x748) & 0x20U) &&
            !(io.read(io.ctx, 0x308) & 9U) && violin_dpu_base(io) == target) {
            latched = true; break;
        }
        io.delay(io.ctx);
    }
    if (latched) {
        /* One additional fresh hardware frame boundary drains old scanout.
         * A synthetic IOMFB timer is never an ownership acknowledgement.
         */
        io.write(io.ctx, 0x724, 1U);
        for (unsigned i = 0; i < 10000; ++i) {
            if ((io.read(io.ctx, 0x748) & 1U) && violin_dpu_base(io) == target) {
                s->front = next; return true;
            }
            io.delay(io.ctx);
        }
    }
    s->fault = true;
    return false;
}
#endif
