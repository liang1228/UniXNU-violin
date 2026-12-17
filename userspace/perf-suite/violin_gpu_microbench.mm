// SPDX-License-Identifier: MIT
// violin_gpu_microbench.mm — iPadOS 27.0.1 arm64e Metal GPU microbenchmark suite
// Adapted from Snapdragon-Hackintosh/tools/perf-suite/gpu_microbench.mm (Metal only).
// Links ONLY Foundation, Metal, libSystem, libc++ (NO OpenCL, NO AppKit, NO PrivateFrameworks).

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <objc/message.h>
#include <mach/mach_time.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "ViolinGpuBenchCore.h"

static double now_ms(void) {
    static mach_timebase_info_data_t tb = { 0u, 0u };
    if (tb.denom == 0u) {
        mach_timebase_info(&tb);
    }
    return (double)mach_absolute_time() * (double)tb.numer / (double)tb.denom / 1e6;
}

static NSString *const kMetalSource = @R"(
#include <metal_stdlib>
using namespace metal;

kernel void bw_scalar(device const float* src [[buffer(0)]],
                      device float* dst [[buffer(1)]],
                      uint gid [[thread_position_in_grid]]) {
    dst[gid] = src[gid] * 1.0001f + 0.5f;
}

kernel void bw_vec4(device const float4* src [[buffer(0)]],
                    device float4* dst [[buffer(1)]],
                    uint gid [[thread_position_in_grid]]) {
    dst[gid] = src[gid] * 1.0001f + 0.5f;
}

kernel void alu_fp32_fma(device float4* dst [[buffer(0)]],
                         constant uint& iters [[buffer(1)]],
                         uint gid [[thread_position_in_grid]]) {
    float4 a = float4(float(gid & 255u) * 0.001f + 0.1f, 0.2f, 0.3f, 0.4f);
    float4 b = float4(1.00001f, 0.99999f, 1.00002f, 0.99998f);
    float4 c = float4(0.0001f, -0.0001f, 0.0002f, -0.0002f);
    float4 d = float4(0.5f, 0.6f, 0.7f, 0.8f);
    for (uint i = 0u; i < iters; ++i) {
        a = fma(a, b, c);
        d = fma(d, b, a);
        a = fma(a, b, d);
        d = fma(d, b, c);
    }
    dst[gid] = a + d;
}

kernel void alu_fp16_fma(device half4* dst [[buffer(0)]],
                         constant uint& iters [[buffer(1)]],
                         uint gid [[thread_position_in_grid]]) {
    half4 a = half4(half(gid & 15u) * 0.01h + 0.1h, 0.2h, 0.3h, 0.4h);
    half4 b = half4(0.999h, 1.001h, 0.998h, 1.002h);
    half4 c = half4(0.001h, -0.001h, 0.002h, -0.002h);
    half4 d = half4(0.5h, 0.6h, 0.7h, 0.8h);
    for (uint i = 0u; i < iters; ++i) {
        a = fma(a, b, c);
        d = fma(d, b, a);
        a = fma(a, b, d);
        d = fma(d, b, c);
    }
    dst[gid] = a + d;
}

kernel void small_noop(device uint* buf [[buffer(0)]],
                       uint gid [[thread_position_in_grid]]) {
    if (gid < 64u) {
        buf[gid] = buf[gid] + 1u;
    }
}

kernel void gemm_tiled(device const float* A [[buffer(0)]],
                       device const float* B [[buffer(1)]],
                       device float* C [[buffer(2)]],
                       constant uint& N [[buffer(3)]],
                       uint2 tid [[thread_position_in_threadgroup]],
                       uint2 gid [[thread_position_in_grid]]) {
    threadgroup float As[16][16];
    threadgroup float Bs[16][16];
    float acc = 0.0f;
    uint tiles = N / 16u;
    for (uint t = 0u; t < tiles; ++t) {
        As[tid.y][tid.x] = A[gid.y * N + (t * 16u + tid.x)];
        Bs[tid.y][tid.x] = B[(t * 16u + tid.y) * N + gid.x];
        threadgroup_barrier(mem_flags::mem_threadgroup);
        for (uint k = 0u; k < 16u; ++k) {
            acc = fma(As[tid.y][k], Bs[k][tid.x], acc);
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);
    }
    C[gid.y * N + gid.x] = acc;
}

struct VSOut {
    float4 pos [[position]];
    float2 uv;
};

vertex VSOut fs_quad_vs(uint vid [[vertex_id]]) {
    float2 pos[3] = { float2(-1.0f, -1.0f), float2(3.0f, -1.0f), float2(-1.0f, 3.0f) };
    float2 uv[3]  = { float2(0.0f, 0.0f),   float2(2.0f, 0.0f),  float2(0.0f, 2.0f) };
    VSOut o;
    o.pos = float4(pos[vid], 0.0f, 1.0f);
    o.uv = uv[vid];
    return o;
}

fragment half4 blur_fs(VSOut in [[stage_in]],
                       texture2d<half> src [[texture(0)]],
                       constant float2& stepUV [[buffer(0)]]) {
    constexpr sampler s(filter::linear, address::clamp_to_edge);
    const half w[5] = { 0.227027h, 0.1945946h, 0.1216216h, 0.054054h, 0.016216h };
    half4 acc = src.sample(s, in.uv) * w[0];
    for (int i = 1; i < 5; ++i) {
        float2 off = stepUV * float(i);
        acc += src.sample(s, in.uv + off) * w[i];
        acc += src.sample(s, in.uv - off) * w[i];
    }
    return acc;
}
)";

struct BenchMetric {
    std::string key;
    double value;
    std::string unit;
    std::string detail;
};

static void recordMetric(std::vector<BenchMetric> &out, bool jsonMode,
                         const char *key, double val, const char *unit, const char *detail) {
    out.push_back({ key, val, unit, detail ? detail : "" });
    if (!jsonMode) {
        if (detail && detail[0] != '\0') {
            printf("%s: %.2f %s (%s)\n", key, val, unit, detail);
        } else {
            printf("%s: %.2f %s\n", key, val, unit);
        }
        fflush(stdout);
    }
}

static id<MTLComputePipelineState> makeComputePSO(id<MTLDevice> dev, id<MTLLibrary> lib,
                                                  NSString *name, std::string &errOut) {
    NSError *err = nil;
    id<MTLFunction> fn = [lib newFunctionWithName:name];
    if (!fn) {
        errOut = std::string("Missing Metal kernel function: ") + name.UTF8String;
        return nil;
    }
    id<MTLComputePipelineState> pso = [dev newComputePipelineStateWithFunction:fn error:&err];
    if (!pso) {
        errOut = std::string("Compute PSO failed for ") + name.UTF8String + ": " +
                 (err ? err.localizedDescription.UTF8String : "unknown");
        return nil;
    }
    return pso;
}

static bool commitAndWait(id<MTLCommandBuffer> cb, const char *label, std::string &errOut) {
    if (!cb) {
        errOut = std::string("Nil commandBuffer in ") + label;
        return false;
    }
    [cb commit];
    [cb waitUntilCompleted];
    if (cb.status == MTLCommandBufferStatusError) {
        errOut = std::string("GPU commandBuffer error in ") + label + ": " +
                 (cb.error ? cb.error.localizedDescription.UTF8String : "unknown");
        return false;
    }
    return true;
}

static void emitErrorAndExit(bool jsonMode, const std::string &msg) {
    if (jsonMode) {
        printf("{\"tool\":\"violin_gpu_microbench\",\"ok\":false,\"error\":\"%s\"}\n", msg.c_str());
    } else {
        fprintf(stderr, "ERROR: %s\n", msg.c_str());
    }
}

static id<MTLTexture> makeRenderTex(id<MTLDevice> dev, NSUInteger w, NSUInteger h, bool &usedPrivate) {
    MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                  width:w
                                                                                 height:h
                                                                              mipmapped:NO];
    td.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead;
    td.storageMode = MTLStorageModePrivate;
    id<MTLTexture> tex = [dev newTextureWithDescriptor:td];
    if (tex) {
        usedPrivate = true;
        return tex;
    }
    td.storageMode = MTLStorageModeShared;
    usedPrivate = false;
    return [dev newTextureWithDescriptor:td];
}

static void printUsage(void) {
    printf("Usage: violin_gpu_microbench [--iters N] [--quick] [--json] [--blur-width W] [--blur-height H]\n");
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        vgb_config_t cfg;
        if (vgb_parse_cli_args(argc, argv, &cfg) != 0) {
            fprintf(stderr, "Invalid CLI arguments.\n");
            printUsage();
            return 2;
        }
        if (cfg.show_help) {
            printUsage();
            return 0;
        }

        const bool jsonMode = (cfg.json != 0);
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        if (!dev) {
            emitErrorAndExit(jsonMode, "MTLCreateSystemDefaultDevice returned nil (no Metal GPU available)");
            return 1;
        }

        const char *devName = dev.name ? dev.name.UTF8String : "unknown";
        const double maxBufMiB = (double)dev.maxBufferLength / (1024.0 * 1024.0);
        const size_t tgMemKiB = (size_t)(dev.maxThreadgroupMemoryLength / 1024u);
        const int unified = dev.hasUnifiedMemory ? 1 : 0;

        if (!jsonMode) {
            printf("METAL_DEVICE: name=\"%s\" maxBuf=%.2fMiB tgMem=%zuKiB unified=%d\n",
                   devName, maxBufMiB, tgMemKiB, unified);
            fflush(stdout);
        }

        NSError *err = nil;
        id<MTLLibrary> lib = [dev newLibraryWithSource:kMetalSource options:nil error:&err];
        if (!lib) {
            std::string msg = std::string("Metal shader compile failed: ") +
                              (err ? err.localizedDescription.UTF8String : "unknown");
            emitErrorAndExit(jsonMode, msg);
            return 1;
        }

        id<MTLCommandQueue> q = [dev newCommandQueue];
        if (!q) {
            emitErrorAndExit(jsonMode, "Failed to create MTLCommandQueue");
            return 1;
        }

        std::string errMsg;
        id<MTLComputePipelineState> psoBwScalar = makeComputePSO(dev, lib, @"bw_scalar", errMsg);
        id<MTLComputePipelineState> psoBwVec4   = makeComputePSO(dev, lib, @"bw_vec4", errMsg);
        id<MTLComputePipelineState> psoFp32     = makeComputePSO(dev, lib, @"alu_fp32_fma", errMsg);
        id<MTLComputePipelineState> psoFp16     = makeComputePSO(dev, lib, @"alu_fp16_fma", errMsg);
        id<MTLComputePipelineState> psoNoop     = makeComputePSO(dev, lib, @"small_noop", errMsg);
        id<MTLComputePipelineState> psoGemm     = makeComputePSO(dev, lib, @"gemm_tiled", errMsg);
        if (!psoBwScalar || !psoBwVec4 || !psoFp32 || !psoFp16 || !psoNoop || !psoGemm) {
            emitErrorAndExit(jsonMode, errMsg);
            return 1;
        }

        if (!jsonMode) {
            printf("PSO_WIDTHS: bw_scalar=(tew=%zu,max=%zu) bw_vec4=(tew=%zu,max=%zu) fp32=(tew=%zu,max=%zu) fp16=(tew=%zu,max=%zu) gemm=(tew=%zu,max=%zu)\n",
                   (size_t)psoBwScalar.threadExecutionWidth, (size_t)psoBwScalar.maxTotalThreadsPerThreadgroup,
                   (size_t)psoBwVec4.threadExecutionWidth, (size_t)psoBwVec4.maxTotalThreadsPerThreadgroup,
                   (size_t)psoFp32.threadExecutionWidth, (size_t)psoFp32.maxTotalThreadsPerThreadgroup,
                   (size_t)psoFp16.threadExecutionWidth, (size_t)psoFp16.maxTotalThreadsPerThreadgroup,
                   (size_t)psoGemm.threadExecutionWidth, (size_t)psoGemm.maxTotalThreadsPerThreadgroup);
            fflush(stdout);
        }

        std::vector<BenchMetric> metrics;
        bool sgemmVerified = false;
        double sgemmRelErr = 0.0;

        // 1. Memory Bandwidth (64 MiB src + 64 MiB dst = 128 MiB traffic per pass)
        {
            const uint64_t bytes = 64ULL * 1024ULL * 1024ULL;
            id<MTLBuffer> src = [dev newBufferWithLength:(NSUInteger)bytes options:MTLResourceStorageModeShared];
            id<MTLBuffer> dst = [dev newBufferWithLength:(NSUInteger)bytes options:MTLResourceStorageModeShared];
            if (!src || !dst) {
                emitErrorAndExit(jsonMode, "Failed to allocate 64 MiB Metal bandwidth buffers");
                return 1;
            }
            float *sp = (float *)src.contents;
            const size_t nFloats = (size_t)(bytes / sizeof(float));
            for (size_t i = 0u; i < nFloats; i += 64u) {
                sp[i] = 1.5f;
            }
            memset(dst.contents, 0, (size_t)bytes);

            auto benchBW = [&](id<MTLComputePipelineState> pso, size_t elems, const char *tag) -> bool {
                NSUInteger tg = (pso.maxTotalThreadsPerThreadgroup < 256u) ? pso.maxTotalThreadsPerThreadgroup : 256u;
                if (tg == 0u) tg = 64u;
                NSUInteger groups = (NSUInteger)(elems / tg);

                // Warmup
                id<MTLCommandBuffer> wcb = [q commandBuffer];
                id<MTLComputeCommandEncoder> we = [wcb computeCommandEncoder];
                [we setComputePipelineState:pso];
                [we setBuffer:src offset:0 atIndex:0];
                [we setBuffer:dst offset:0 atIndex:1];
                [we dispatchThreadgroups:MTLSizeMake(groups, 1, 1) threadsPerThreadgroup:MTLSizeMake(tg, 1, 1)];
                [we endEncoding];
                if (!commitAndWait(wcb, tag, errMsg)) return false;

                double t0 = now_ms();
                id<MTLCommandBuffer> cb = [q commandBuffer];
                id<MTLComputeCommandEncoder> enc = [cb computeCommandEncoder];
                [enc setComputePipelineState:pso];
                for (int i = 0; i < cfg.bw_iters; ++i) {
                    [enc setBuffer:src offset:0 atIndex:0];
                    [enc setBuffer:dst offset:0 atIndex:1];
                    [enc dispatchThreadgroups:MTLSizeMake(groups, 1, 1) threadsPerThreadgroup:MTLSizeMake(tg, 1, 1)];
                }
                [enc endEncoding];
                if (!commitAndWait(cb, tag, errMsg)) return false;
                double dt = now_ms() - t0;
                double gbps = vgb_bw_gbps(bytes, cfg.bw_iters, dt);
                float checkVal = ((const float *)dst.contents)[0];
                char detail[128];
                snprintf(detail, sizeof(detail), "%.2f ms for %d x 128MB dst0=%.4f", dt, cfg.bw_iters, checkVal);
                recordMetric(metrics, jsonMode, tag, gbps, "GB/s", detail);
                return true;
            };

            if (!benchBW(psoBwScalar, (size_t)(bytes / 4u), "BENCH_BW_SCALAR") ||
                !benchBW(psoBwVec4,   (size_t)(bytes / 16u), "BENCH_BW_VEC4")) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
        }

        // 2. FP32 & FP16 ALU Throughput (GFLOPS)
        {
            const uint32_t elems = 262144u;
            const uint32_t innerIters = cfg.quick ? 512u : 1024u;
            id<MTLBuffer> dst32 = [dev newBufferWithLength:(NSUInteger)elems * 16u options:MTLResourceStorageModeShared];
            id<MTLBuffer> dst16 = [dev newBufferWithLength:(NSUInteger)elems * 8u options:MTLResourceStorageModeShared];
            if (!dst32 || !dst16) {
                emitErrorAndExit(jsonMode, "Failed to allocate ALU output buffers");
                return 1;
            }

            auto benchALU = [&](id<MTLComputePipelineState> pso, id<MTLBuffer> dst, const char *tag) -> bool {
                NSUInteger tg = (pso.maxTotalThreadsPerThreadgroup < 256u) ? pso.maxTotalThreadsPerThreadgroup : 256u;
                if (tg == 0u) tg = 64u;
                NSUInteger groups = (NSUInteger)(elems / tg);

                id<MTLCommandBuffer> wcb = [q commandBuffer];
                id<MTLComputeCommandEncoder> we = [wcb computeCommandEncoder];
                [we setComputePipelineState:pso];
                [we setBuffer:dst offset:0 atIndex:0];
                [we setBytes:&innerIters length:sizeof(innerIters) atIndex:1];
                [we dispatchThreadgroups:MTLSizeMake(groups, 1, 1) threadsPerThreadgroup:MTLSizeMake(tg, 1, 1)];
                [we endEncoding];
                if (!commitAndWait(wcb, tag, errMsg)) return false;

                double t0 = now_ms();
                id<MTLCommandBuffer> cb = [q commandBuffer];
                id<MTLComputeCommandEncoder> enc = [cb computeCommandEncoder];
                [enc setComputePipelineState:pso];
                [enc setBuffer:dst offset:0 atIndex:0];
                [enc setBytes:&innerIters length:sizeof(innerIters) atIndex:1];
                for (int r = 0; r < cfg.alu_reps; ++r) {
                    [enc dispatchThreadgroups:MTLSizeMake(groups, 1, 1) threadsPerThreadgroup:MTLSizeMake(tg, 1, 1)];
                }
                [enc endEncoding];
                if (!commitAndWait(cb, tag, errMsg)) return false;
                double dt = now_ms() - t0;
                double gflops = vgb_alu_gflops(elems, innerIters, 32u, (uint32_t)cfg.alu_reps, dt);
                char detail[128];
                snprintf(detail, sizeof(detail), "%.3f TFLOPS, %.2f ms, iters=%u reps=%d",
                         gflops / 1000.0, dt, innerIters, cfg.alu_reps);
                recordMetric(metrics, jsonMode, tag, gflops, "GFLOPS", detail);
                return true;
            };

            if (!benchALU(psoFp32, dst32, "BENCH_ALU_FP32_FMA") ||
                !benchALU(psoFp16, dst16, "BENCH_ALU_FP16_FMA")) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
        }

        // 3. Tiled SGEMM 1024x1024 with numerical verification against CPU reference
        {
            const uint32_t N = 1024u;
            const size_t matBytes = (size_t)N * (size_t)N * sizeof(float);
            id<MTLBuffer> A = [dev newBufferWithLength:matBytes options:MTLResourceStorageModeShared];
            id<MTLBuffer> B = [dev newBufferWithLength:matBytes options:MTLResourceStorageModeShared];
            id<MTLBuffer> C = [dev newBufferWithLength:matBytes options:MTLResourceStorageModeShared];
            if (!A || !B || !C) {
                emitErrorAndExit(jsonMode, "Failed to allocate SGEMM 1024x1024 buffers");
                return 1;
            }
            float *ap = (float *)A.contents;
            float *bp = (float *)B.contents;
            for (uint32_t i = 0u; i < N * N; ++i) {
                ap[i] = (float)(i & 7u) * 0.1f;
                bp[i] = (float)((i + 3u) & 7u) * 0.1f;
            }
            memset(C.contents, 0, matBytes);

            // Warmup
            id<MTLCommandBuffer> wcb = [q commandBuffer];
            id<MTLComputeCommandEncoder> we = [wcb computeCommandEncoder];
            [we setComputePipelineState:psoGemm];
            [we setBuffer:A offset:0 atIndex:0];
            [we setBuffer:B offset:0 atIndex:1];
            [we setBuffer:C offset:0 atIndex:2];
            [we setBytes:&N length:sizeof(N) atIndex:3];
            [we dispatchThreadgroups:MTLSizeMake(N / 16u, N / 16u, 1) threadsPerThreadgroup:MTLSizeMake(16, 16, 1)];
            [we endEncoding];
            if (!commitAndWait(wcb, "SGEMM_WARMUP", errMsg)) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }

            double t0 = now_ms();
            id<MTLCommandBuffer> cb = [q commandBuffer];
            id<MTLComputeCommandEncoder> enc = [cb computeCommandEncoder];
            [enc setComputePipelineState:psoGemm];
            [enc setBuffer:A offset:0 atIndex:0];
            [enc setBuffer:B offset:0 atIndex:1];
            [enc setBuffer:C offset:0 atIndex:2];
            [enc setBytes:&N length:sizeof(N) atIndex:3];
            for (int r = 0; r < cfg.sgemm_reps; ++r) {
                [enc dispatchThreadgroups:MTLSizeMake(N / 16u, N / 16u, 1) threadsPerThreadgroup:MTLSizeMake(16, 16, 1)];
            }
            [enc endEncoding];
            if (!commitAndWait(cb, "BENCH_SGEMM_1024", errMsg)) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
            double dt = now_ms() - t0;
            double gflops = vgb_sgemm_gflops(N, (uint32_t)cfg.sgemm_reps, dt);
            const float c0 = ((const float *)C.contents)[0];
            const double ref0 = vgb_sgemm_ref_element(N, 0u, 0u);
            sgemmRelErr = (ref0 > 0.0) ? (fabs((double)c0 - ref0) / ref0) : fabs((double)c0 - ref0);
            sgemmVerified = (sgemmRelErr < 1e-3);
            char detail[128];
            snprintf(detail, sizeof(detail), "%.2f ms for %d reps, C[0]=%.2f ref=%.2f err=%.2e ok=%d",
                     dt, cfg.sgemm_reps, c0, ref0, sgemmRelErr, sgemmVerified ? 1 : 0);
            recordMetric(metrics, jsonMode, "BENCH_SGEMM_1024", gflops, "GFLOPS", detail);
        }

        // 4. 3K Liquid Glass 6-pass Blur Chain (default 3200x2136 native violin panel)
        {
            vgb_blur_dims_t bd;
            vgb_blur_stage_dims(cfg.blur_w, cfg.blur_h, &bd);

            MTLRenderPipelineDescriptor *rpd = [MTLRenderPipelineDescriptor new];
            rpd.vertexFunction = [lib newFunctionWithName:@"fs_quad_vs"];
            rpd.fragmentFunction = [lib newFunctionWithName:@"blur_fs"];
            rpd.colorAttachments[0].pixelFormat = MTLPixelFormatBGRA8Unorm;
            id<MTLRenderPipelineState> rpso = [dev newRenderPipelineStateWithDescriptor:rpd error:&err];
            if (!rpso) {
                std::string msg = std::string("Blur RenderPSO failed: ") +
                                  (err ? err.localizedDescription.UTF8String : "unknown");
                emitErrorAndExit(jsonMode, msg);
                return 1;
            }

            bool privFlags[6] = {};
            id<MTLTexture> tFullA = makeRenderTex(dev, bd.full_w, bd.full_h, privFlags[0]);
            id<MTLTexture> tFullB = makeRenderTex(dev, bd.full_w, bd.full_h, privFlags[1]);
            id<MTLTexture> tHalfA = makeRenderTex(dev, bd.half_w, bd.half_h, privFlags[2]);
            id<MTLTexture> tHalfB = makeRenderTex(dev, bd.half_w, bd.half_h, privFlags[3]);
            id<MTLTexture> tQuarA = makeRenderTex(dev, bd.quar_w, bd.quar_h, privFlags[4]);
            id<MTLTexture> tQuarB = makeRenderTex(dev, bd.quar_w, bd.quar_h, privFlags[5]);
            if (!tFullA || !tFullB || !tHalfA || !tHalfB || !tQuarA || !tQuarB) {
                emitErrorAndExit(jsonMode, "Failed to allocate 6-pass blur pyramid textures");
                return 1;
            }

            // Seed tFullA with a deterministic non-zero gradient via a clear pass
            {
                id<MTLCommandBuffer> scb = [q commandBuffer];
                MTLRenderPassDescriptor *srp = [MTLRenderPassDescriptor renderPassDescriptor];
                srp.colorAttachments[0].texture = tFullA;
                srp.colorAttachments[0].loadAction = MTLLoadActionClear;
                srp.colorAttachments[0].clearColor = MTLClearColorMake(0.25, 0.55, 0.85, 1.0);
                srp.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> se = [scb renderCommandEncoderWithDescriptor:srp];
                [se endEncoding];
                if (!commitAndWait(scb, "BLUR_SEED", errMsg)) {
                    emitErrorAndExit(jsonMode, errMsg);
                    return 1;
                }
            }

            auto runBlurFrame = [&]() -> bool {
                id<MTLCommandBuffer> cb = [q commandBuffer];
                id<MTLTexture> srcs[6] = { tFullA, tHalfA, tQuarA, tQuarB, tQuarA, tHalfB };
                id<MTLTexture> dsts[6] = { tHalfA, tQuarA, tQuarB, tQuarA, tHalfB, tFullB };
                float sx[6] = {
                    1.0f / (float)bd.full_w, 1.0f / (float)bd.half_w, 1.0f / (float)bd.quar_w,
                    0.0f, 1.0f / (float)bd.quar_w, 1.0f / (float)bd.half_w
                };
                float sy[6] = {
                    0.0f, 1.0f / (float)bd.half_h, 0.0f,
                    1.0f / (float)bd.quar_h, 1.0f / (float)bd.quar_h, 0.0f
                };
                for (int p = 0; p < 6; ++p) {
                    MTLRenderPassDescriptor *rp = [MTLRenderPassDescriptor renderPassDescriptor];
                    rp.colorAttachments[0].texture = dsts[p];
                    rp.colorAttachments[0].loadAction = MTLLoadActionDontCare;
                    rp.colorAttachments[0].storeAction = MTLStoreActionStore;
                    id<MTLRenderCommandEncoder> re = [cb renderCommandEncoderWithDescriptor:rp];
                    [re setRenderPipelineState:rpso];
                    [re setFragmentTexture:srcs[p] atIndex:0];
                    float step[2] = { sx[p], sy[p] };
                    [re setFragmentBytes:step length:sizeof(step) atIndex:0];
                    [re drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
                    [re endEncoding];
                }
                return commitAndWait(cb, "BENCH_BLUR_3K_6PASS", errMsg);
            };

            if (!runBlurFrame()) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
            std::vector<double> times;
            times.reserve((size_t)cfg.blur_frames);
            for (int f = 0; f < cfg.blur_frames; ++f) {
                double t0 = now_ms();
                if (!runBlurFrame()) {
                    emitErrorAndExit(jsonMode, errMsg);
                    return 1;
                }
                times.push_back(now_ms() - t0);
            }
            vgb_timing_stats_t st;
            vgb_compute_stats(times.data(), times.size(), &st);
            char detail[160];
            snprintf(detail, sizeof(detail),
                     "p50=%.2f ms p95=%.2f ms max=%.2f ms fps=%.1f res=%ux%u storage=%s",
                     st.p50_ms, st.p95_ms, st.max_ms, st.fps,
                     bd.full_w, bd.full_h, privFlags[0] ? "private" : "shared");
            recordMetric(metrics, jsonMode, "BENCH_BLUR_3K_6PASS", st.avg_ms, "ms", detail);
            char fpsDetail[96];
            snprintf(fpsDetail, sizeof(fpsDetail), "res=%ux%u frames=%d", bd.full_w, bd.full_h, cfg.blur_frames);
            recordMetric(metrics, jsonMode, "BENCH_BLUR_3K_6PASS_FPS", st.fps, "FPS", fpsDetail);
        }

        // 5. Dispatch & Synchronous Submit Latency (us/dispatch, us/submit)
        {
            id<MTLBuffer> bSame = [dev newBufferWithLength:4096 options:MTLResourceStorageModeShared];
            id<MTLBuffer> bIndep[8];
            for (int i = 0; i < 8; ++i) {
                bIndep[i] = [dev newBufferWithLength:4096 options:MTLResourceStorageModeShared];
            }
            if (!bSame) {
                emitErrorAndExit(jsonMode, "Failed to allocate dispatch latency buffers");
                return 1;
            }
            memset(bSame.contents, 0, 4096);

            // 5a. Batched RAW same-buffer dispatches
            double t0 = now_ms();
            id<MTLCommandBuffer> cb = [q commandBuffer];
            id<MTLComputeCommandEncoder> enc = [cb computeCommandEncoder];
            [enc setComputePipelineState:psoNoop];
            [enc setBuffer:bSame offset:0 atIndex:0];
            for (int i = 0; i < cfg.dispatch_n; ++i) {
                [enc dispatchThreadgroups:MTLSizeMake(1, 1, 1) threadsPerThreadgroup:MTLSizeMake(64, 1, 1)];
            }
            [enc endEncoding];
            if (!commitAndWait(cb, "BENCH_DISPATCH_RAW", errMsg)) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
            double dtSame = now_ms() - t0;
            char dRaw[96];
            snprintf(dRaw, sizeof(dRaw), "%.2f ms for %d dispatches", dtSame, cfg.dispatch_n);
            recordMetric(metrics, jsonMode, "BENCH_DISPATCH_RAW",
                         vgb_dispatch_us_per_op(dtSame, (uint32_t)cfg.dispatch_n), "us/dispatch", dRaw);

            // 5b. Batched independent-buffer dispatches
            t0 = now_ms();
            cb = [q commandBuffer];
            enc = [cb computeCommandEncoder];
            [enc setComputePipelineState:psoNoop];
            for (int i = 0; i < cfg.dispatch_n; ++i) {
                [enc setBuffer:bIndep[i & 7] offset:0 atIndex:0];
                [enc dispatchThreadgroups:MTLSizeMake(1, 1, 1) threadsPerThreadgroup:MTLSizeMake(64, 1, 1)];
            }
            [enc endEncoding];
            if (!commitAndWait(cb, "BENCH_DISPATCH_INDEP", errMsg)) {
                emitErrorAndExit(jsonMode, errMsg);
                return 1;
            }
            double dtIndep = now_ms() - t0;
            char dIndep[96];
            snprintf(dIndep, sizeof(dIndep), "%.2f ms for %d dispatches", dtIndep, cfg.dispatch_n);
            recordMetric(metrics, jsonMode, "BENCH_DISPATCH_INDEP",
                         vgb_dispatch_us_per_op(dtIndep, (uint32_t)cfg.dispatch_n), "us/dispatch", dIndep);

            // 5c. Per-CB synchronous commit + waitUntilCompleted
            t0 = now_ms();
            for (int i = 0; i < cfg.submit_m; ++i) {
                @autoreleasepool {
                    id<MTLCommandBuffer> c = [q commandBuffer];
                    id<MTLComputeCommandEncoder> e = [c computeCommandEncoder];
                    [e setComputePipelineState:psoNoop];
                    [e setBuffer:bSame offset:0 atIndex:0];
                    [e dispatchThreadgroups:MTLSizeMake(1, 1, 1) threadsPerThreadgroup:MTLSizeMake(64, 1, 1)];
                    [e endEncoding];
                    if (!commitAndWait(c, "BENCH_DISPATCH_SUBMIT", errMsg)) {
                        emitErrorAndExit(jsonMode, errMsg);
                        return 1;
                    }
                }
            }
            double dtSub = now_ms() - t0;
            char dSub[96];
            snprintf(dSub, sizeof(dSub), "%.2f ms for %d submits", dtSub, cfg.submit_m);
            recordMetric(metrics, jsonMode, "BENCH_DISPATCH_SUBMIT",
                         vgb_dispatch_us_per_op(dtSub, (uint32_t)cfg.submit_m), "us/submit", dSub);
        }

        if (jsonMode) {
            printf("{\n");
            printf("  \"tool\": \"violin_gpu_microbench\",\n");
            printf("  \"ok\": true,\n");
            printf("  \"device\": {\n");
            printf("    \"name\": \"%s\",\n", devName);
            printf("    \"max_buffer_mib\": %.2f,\n", maxBufMiB);
            printf("    \"max_threadgroup_kib\": %zu,\n", tgMemKiB);
            printf("    \"unified_memory\": %s,\n", unified ? "true" : "false");
            printf("    \"sgemm_verified\": %s,\n", sgemmVerified ? "true" : "false");
            printf("    \"sgemm_rel_err\": %.6e\n", sgemmRelErr);
            printf("  },\n");
            printf("  \"benchmarks\": {\n");
            for (size_t i = 0; i < metrics.size(); ++i) {
                const BenchMetric &m = metrics[i];
                printf("    \"%s\": { \"value\": %.4f, \"unit\": \"%s\", \"detail\": \"%s\" }%s\n",
                       m.key.c_str(), m.value, m.unit.c_str(), m.detail.c_str(),
                       (i + 1u < metrics.size()) ? "," : "");
            }
            printf("  }\n");
            printf("}\n");
        }

        return 0;
    }
}
