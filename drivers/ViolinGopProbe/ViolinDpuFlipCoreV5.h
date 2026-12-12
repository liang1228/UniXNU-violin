/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef VIOLIN_DPU_FLIP_CORE_V5_H
#define VIOLIN_DPU_FLIP_CORE_V5_H
#include <stdint.h>
#include <stdbool.h>

/* O1 offsets: running FDT + MiCode dpu_hw_{rdma,ctl,intr}_ops and hw_reg.
 * Step 12 4-Buffer Pipelined Async Flip:
 *   - Maintains 4 physically contiguous linear RCH9 scanout buffers (count == 4):
 *       * `front`    : actively scanning on panel
 *       * `queued`   : programmed into shadow register, awaiting next VSYNC
 *       * `draining` : previous `front`, kept untouched for >= 1 full extra VSYNC (>= 8.33 ms)
 *                      so RDMA EOF completely drains before FastFB workers ever touch it again
 *       * `next`     : `(queued + 1) % 4`, guaranteed >= 1 full frame past scanout -> zero flicker!
 *   - Eliminates occasional flicker seen on fast (<8.33 ms) consecutive Settings frames with 3 buffers,
 *     while preserving zero-stall 120 Hz throughput.
 */
struct ViolinDpuIo {
    void *ctx;
    uint32_t (*read)(void *, uint32_t);
    void (*write)(void *, uint32_t, uint32_t);
    void (*delay)(void *);
};

struct ViolinDpuFlip {
    struct ViolinDpuIo io;
    uint64_t pa[4];
    unsigned count;
    unsigned front;
    unsigned queued;
    uint32_t underflows;
    bool pending;
    bool fault;
};

static inline void violin_dpu_blank_band(void *dst, uint64_t stride, uint32_t width,
                                         uint32_t y_start, uint32_t y_count)
{
    for (uint32_t y = y_start; y < y_start + y_count; ++y) {
        volatile uint32_t *row = (volatile uint32_t *)((uint8_t *)dst + y * stride);
        for (uint32_t x = 0; x < width; ++x) row[x] = 0xff000000U;
    }
}

static inline uint64_t violin_dpu_base(struct ViolinDpuIo io)
{
    return (uint64_t)io.read(io.ctx, 0x13034) |
           ((uint64_t)(io.read(io.ctx, 0x13038) & 0xfffU) << 32);
}

static inline unsigned violin_dpu_flip_next_index(const struct ViolinDpuFlip *s)
{
    if (!s || s->count < 2U) return 0U;
    const unsigned latest = (s->count >= 3U && s->pending) ? s->queued : s->front;
    return (latest + 1U) % s->count;
}

static inline bool violin_dpu_flip_init_n(struct ViolinDpuFlip *s,
                                          struct ViolinDpuIo io, uint64_t front,
                                          uint64_t back1, uint64_t back2, uint64_t back3,
                                          uint64_t bytes, uint32_t stride)
{
    const uint64_t min = 0x24200000ULL, end = 0x34200000ULL;
    const uint64_t limit = 1ULL << 40;
    if (!s || bytes == 0 || front < min || front >= end || bytes > end - front ||
        back1 < 0x100000000ULL || back1 >= limit || bytes > limit - back1 ||
        (front & 0xfffU) || (back1 & 0x3fffU) || stride != 12800 || bytes != 27340800)
        return false;
    unsigned count = 2U;
    if (back2 != 0ULL) {
        if (back2 < 0x100000000ULL || back2 >= limit || bytes > limit - back2 ||
            (back2 & 0x3fffU) || back2 == back1)
            return false;
        count = 3U;
        if (back3 != 0ULL) {
            if (back3 < 0x100000000ULL || back3 >= limit || bytes > limit - back3 ||
                (back3 & 0x3fffU) || back3 == back1 || back3 == back2)
                return false;
            count = 4U;
        }
    }
    if ((io.read(io.ctx, 0x300) & 0x3ffU) != (1U << 9) ||
        (io.read(io.ctx, 0x30c) & 1U) != 1U ||
        (io.read(io.ctx, 0x130dc) & 7U) != 2U ||
        (io.read(io.ctx, 0x13000) & 0xc00001U) != 0U ||
        (io.read(io.ctx, 0x13084) & 0xffU) != 8U ||
        (io.read(io.ctx, 0x1304c) & 0xffffU) != stride ||
        (io.read(io.ctx, 0x18004) != 0x08580c80U) ||
        (io.read(io.ctx, 0x308) & 9U) || violin_dpu_base(io) != front)
        return false;
    s->io = io;
    s->pa[0] = front;
    s->pa[1] = back1;
    s->pa[2] = back2;
    s->pa[3] = back3;
    s->count = count;
    s->front = 0U;
    s->queued = 0U;
    s->underflows = 0U;
    s->pending = false;
    s->fault = false;
    return true;
}

static inline bool violin_dpu_flip_init(struct ViolinDpuFlip *s,
                                        struct ViolinDpuIo io, uint64_t front,
                                        uint64_t back, uint64_t bytes, uint32_t stride)
{
    return violin_dpu_flip_init_n(s, io, front, back, 0ULL, 0ULL, bytes, stride);
}

static inline bool violin_dpu_flip_wait_pending(struct ViolinDpuFlip *s)
{
    if (!s || s->fault) return false;
    if (!s->pending) return true;
    struct ViolinDpuIo io = s->io;
    const uint64_t target = s->pa[s->queued];
    bool latched = false;
    for (unsigned i = 0; i < 10000U; ++i) {
        if ((io.read(io.ctx, 0x748) & 0x20U) &&
            !(io.read(io.ctx, 0x308) & 9U) && violin_dpu_base(io) == target) {
            latched = true;
            break;
        }
        io.delay(io.ctx);
    }
    if (!latched) {
        s->fault = true;
        return false;
    }
    s->front = s->queued;
    s->pending = false;
    return true;
}

static inline bool violin_dpu_flip_commit(struct ViolinDpuFlip *s)
{
    if (!s || s->fault || s->count < 2U || s->count > 4U) return false;
    struct ViolinDpuIo io = s->io;
    const unsigned next = violin_dpu_flip_next_index(s);
    const uint64_t target = s->pa[next];

    if (s->count >= 3U) {
        if (!violin_dpu_flip_wait_pending(s)) return false;
        if ((io.read(io.ctx, 0x308) & 9U) || violin_dpu_base(io) != s->pa[s->front]) {
            s->fault = true;
            return false;
        }
        if (io.read(io.ctx, 0x748) & 0x100U) {
            ++s->underflows;
        }
        io.write(io.ctx, 0x724, 0x121U);
        io.write(io.ctx, 0x13034, (uint32_t)target);
        io.write(io.ctx, 0x13038, (uint32_t)(target >> 32));
        io.write(io.ctx, 0x304, io.read(io.ctx, 0x304) | 1U);
        io.write(io.ctx, 0x308, io.read(io.ctx, 0x308) | 1U);
        s->queued = next;
        s->pending = true;
        return true;
    }

    if ((io.read(io.ctx, 0x308) & 9U) || violin_dpu_base(io) != s->pa[s->front]) {
        s->fault = true;
        return false;
    }
    io.write(io.ctx, 0x724, 0x21U);
    io.write(io.ctx, 0x13034, (uint32_t)target);
    io.write(io.ctx, 0x13038, (uint32_t)(target >> 32));
    io.write(io.ctx, 0x304, io.read(io.ctx, 0x304) | 1U);
    io.write(io.ctx, 0x308, io.read(io.ctx, 0x308) | 1U);
    bool latched = false;
    for (unsigned i = 0; i < 10000U; ++i) {
        if ((io.read(io.ctx, 0x748) & 0x20U) &&
            !(io.read(io.ctx, 0x308) & 9U) && violin_dpu_base(io) == target) {
            latched = true;
            break;
        }
        io.delay(io.ctx);
    }
    if (latched) {
        io.write(io.ctx, 0x724, 1U);
        for (unsigned i = 0; i < 10000U; ++i) {
            if ((io.read(io.ctx, 0x748) & 1U) && violin_dpu_base(io) == target) {
                s->front = next;
                return true;
            }
            io.delay(io.ctx);
        }
    }
    s->fault = true;
    return false;
}
#endif
