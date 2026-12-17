// SPDX-License-Identifier: MIT
// violin_pixel_regression.m — iPadOS 27.0.1 arm64e deterministic offscreen Metal +
// CoreImage + IOSurface + CARenderer pixel regression suite.
//
// Links ONLY Foundation, Metal, CoreImage, CoreGraphics, IOSurface, QuartzCore, libSystem.
// Zero AppKit, zero OpenCL, zero PrivateFrameworks, zero macOS-only MTLStorageModeManaged.

#import <CoreGraphics/CoreGraphics.h>
#import <CoreImage/CoreImage.h>
#import <Foundation/Foundation.h>
#import <IOSurface/IOSurfaceRef.h>
#import <Metal/Metal.h>
#import <QuartzCore/QuartzCore.h>

#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ViolinPixelRegCore.h"

static NSString *const kShaderSrc = @
"#include <metal_stdlib>\n"
"using namespace metal;\n"
"\n"
"struct VOut { float4 pos [[position]]; float2 uv; };\n"
"\n"
"vertex VOut v_quad(uint vid [[vertex_id]]) {\n"
"    const float2 pos[6] = {\n"
"        float2(-1.0, -1.0), float2( 1.0, -1.0), float2(-1.0,  1.0),\n"
"        float2(-1.0,  1.0), float2( 1.0, -1.0), float2( 1.0,  1.0)\n"
"    };\n"
"    const float2 uv[6] = {\n"
"        float2(0.0, 1.0), float2(1.0, 1.0), float2(0.0, 0.0),\n"
"        float2(0.0, 0.0), float2(1.0, 1.0), float2(1.0, 0.0)\n"
"    };\n"
"    VOut o;\n"
"    o.pos = float4(pos[vid], 0.0, 1.0);\n"
"    o.uv = uv[vid];\n"
"    return o;\n"
"}\n"
"\n"
"struct RectUniform { float4 rect; float4 color; float z; };\n"
"vertex VOut v_rect(uint vid [[vertex_id]], constant RectUniform& u [[buffer(0)]]) {\n"
"    const float2 c[6] = {\n"
"        float2(u.rect.x, u.rect.y), float2(u.rect.z, u.rect.y), float2(u.rect.x, u.rect.w),\n"
"        float2(u.rect.x, u.rect.w), float2(u.rect.z, u.rect.y), float2(u.rect.z, u.rect.w)\n"
"    };\n"
"    const float2 uv[6] = {\n"
"        float2(0.0, 1.0), float2(1.0, 1.0), float2(0.0, 0.0),\n"
"        float2(0.0, 0.0), float2(1.0, 1.0), float2(1.0, 0.0)\n"
"    };\n"
"    VOut o;\n"
"    o.pos = float4(c[vid], u.z, 1.0);\n"
"    o.uv = uv[vid];\n"
"    return o;\n"
"}\n"
"\n"
"fragment float4 f_uniform_color(constant RectUniform& u [[buffer(0)]]) {\n"
"    return u.color;\n"
"}\n"
"\n"
"fragment float4 f_grad(VOut in [[stage_in]]) {\n"
"    return float4(in.uv.x, in.uv.y, 0.5 * (1.0 - in.uv.x), 1.0);\n"
"}\n"
"\n"
"fragment float4 f_tex_rgba(VOut in [[stage_in]], texture2d<float> tex [[texture(0)]], sampler s [[sampler(0)]]) {\n"
"    return tex.sample(s, in.uv);\n"
"}\n"
"\n"
"fragment float4 f_tex_r8(VOut in [[stage_in]], texture2d<float> mask [[texture(0)]], sampler s [[sampler(0)]]) {\n"
"    float m = mask.sample(s, in.uv, level(1.0)).r;\n"
"    return float4(0.15, 0.65 * m, 0.95 * m, 1.0);\n"
"}\n"
"\n"
"fragment float4 f_quad_4x(VOut in [[stage_in]],\n"
"                          texture2d<float> t0 [[texture(0)]],\n"
"                          texture2d<float> t1 [[texture(1)]],\n"
"                          texture2d<float> t2 [[texture(2)]],\n"
"                          texture2d<float> t3 [[texture(3)]],\n"
"                          sampler s [[sampler(0)]]) {\n"
"    float2 q = fract(in.uv * 2.0);\n"
"    if (in.uv.x < 0.5 && in.uv.y < 0.5) return t0.sample(s, q);\n"
"    if (in.uv.x >= 0.5 && in.uv.y < 0.5) return t1.sample(s, q);\n"
"    if (in.uv.x < 0.5 && in.uv.y >= 0.5) return t2.sample(s, q);\n"
"    return t3.sample(s, q);\n"
"}\n"
"\n"
"vertex float4 v_tri(uint vid [[vertex_id]], constant float& zval [[buffer(0)]]) {\n"
"    const float2 p[3] = { float2(0.0, 0.78), float2(-0.75, -0.65), float2(0.75, -0.65) };\n"
"    return float4(p[vid], zval, 1.0);\n"
"}\n"
"\n"
"fragment float4 f_tri_color() {\n"
"    return float4(0.92, 0.34, 0.18, 1.0);\n"
"}\n"
"\n"
"fragment float4 f_tri_green() {\n"
"    return float4(0.15, 0.88, 0.25, 1.0);\n"
"}\n"
"\n"
"fragment float4 f_fbfetch_pass1(VOut in [[stage_in]]) {\n"
"    return float4(in.uv.x * 0.8, 0.25, 0.7 * (1.0 - in.uv.y), 1.0);\n"
"}\n"
"\n"
"fragment float4 f_multipass_pass2(VOut in [[stage_in]], texture2d<float> prevTex [[texture(0)]], sampler s [[sampler(0)]]) {\n"
"    float4 prev = prevTex.sample(s, in.uv);\n"
"    float ring = smoothstep(0.30, 0.34, length(in.uv - float2(0.5)));\n"
"    float4 overlay = float4(0.95, 0.85, 0.20, 1.0);\n"
"    return mix(overlay, prev * 0.75 + float4(0.1, 0.15, 0.2, 0.0), ring);\n"
"}\n"
"\n"
"kernel void k_tgmem(texture2d<float, access::write> outTex [[texture(0)]],\n"
"                    uint2 gid [[thread_position_in_grid]],\n"
"                    uint2 lid [[thread_position_in_threadgroup]],\n"
"                    uint2 tid [[threadgroup_position_in_grid]]) {\n"
"    threadgroup float tile[8][8];\n"
"    tile[lid.y][lid.x] = float((lid.x ^ lid.y) & 7u) / 7.0;\n"
"    threadgroup_barrier(mem_flags::mem_threadgroup);\n"
"    if (gid.x < outTex.get_width() && gid.y < outTex.get_height()) {\n"
"        float v = tile[lid.y][lid.x];\n"
"        float cx = float(tid.x) / 16.0;\n"
"        float cy = float(tid.y) / 16.0;\n"
"        outTex.write(float4(v, cx, cy, 1.0), gid);\n"
"    }\n"
"}\n";

static NSString *const kFbFetchSrc = @
"#include <metal_stdlib>\n"
"using namespace metal;\n"
"struct VOut { float4 pos [[position]]; float2 uv; };\n"
"fragment float4 f_fbfetch_pass2(VOut in [[stage_in]], float4 prev [[color(0)]]) {\n"
"    float ring = smoothstep(0.30, 0.34, length(in.uv - float2(0.5)));\n"
"    float4 overlay = float4(0.95, 0.85, 0.20, 1.0);\n"
"    return mix(overlay, prev * 0.75 + float4(0.1, 0.15, 0.2, 0.0), ring);\n"
"}\n";

typedef struct {
    float rect[4];
    float color[4];
    float z;
    float _pad[3];
} RectUniform;

static id<MTLTexture> makeRT(id<MTLDevice> dev, uint32_t w, uint32_t h, MTLPixelFormat fmt) {
    MTLTextureDescriptor *d = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:fmt
                                                                                 width:w
                                                                                height:h
                                                                             mipmapped:NO];
    d.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead | MTLTextureUsageShaderWrite;
    d.storageMode = MTLStorageModeShared;
    return [dev newTextureWithDescriptor:d];
}

static id<MTLRenderPipelineState> makeRPS(id<MTLDevice> dev, id<MTLLibrary> lib,
                                          NSString *vs, NSString *fs,
                                          MTLPixelFormat colorFmt,
                                          MTLPixelFormat depthFmt,
                                          BOOL blendAlpha,
                                          NSError **err) {
    MTLRenderPipelineDescriptor *d = [MTLRenderPipelineDescriptor new];
    d.vertexFunction = [lib newFunctionWithName:vs];
    d.fragmentFunction = [lib newFunctionWithName:fs];
    d.colorAttachments[0].pixelFormat = colorFmt;
    if (blendAlpha) {
        d.colorAttachments[0].blendingEnabled = YES;
        d.colorAttachments[0].rgbBlendOperation = MTLBlendOperationAdd;
        d.colorAttachments[0].alphaBlendOperation = MTLBlendOperationAdd;
        d.colorAttachments[0].sourceRGBBlendFactor = MTLBlendFactorSourceAlpha;
        d.colorAttachments[0].destinationRGBBlendFactor = MTLBlendFactorOneMinusSourceAlpha;
        d.colorAttachments[0].sourceAlphaBlendFactor = MTLBlendFactorOne;
        d.colorAttachments[0].destinationAlphaBlendFactor = MTLBlendFactorOneMinusSourceAlpha;
    }
    if (depthFmt != MTLPixelFormatInvalid) {
        d.depthAttachmentPixelFormat = depthFmt;
    }
    return [dev newRenderPipelineStateWithDescriptor:d error:err];
}

static id<MTLTexture> makePatternTex(id<MTLDevice> dev, int w, int h, uint8_t cr, uint8_t cg, uint8_t cb) {
    MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                  width:(NSUInteger)w
                                                                                 height:(NSUInteger)h
                                                                              mipmapped:NO];
    td.usage = MTLTextureUsageShaderRead;
    td.storageMode = MTLStorageModeShared;
    id<MTLTexture> tex = [dev newTextureWithDescriptor:td];
    uint8_t *px = (uint8_t *)malloc((size_t)w * (size_t)h * 4u);
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x) {
            size_t i = ((size_t)y * (size_t)w + (size_t)x) * 4u;
            bool border = (x == 0 || y == 0 || x == w - 1 || y == h - 1);
            bool checker = (((x / 4) + (y / 4)) & 1) != 0;
            px[i + 0] = border ? 255u : (checker ? cb : (uint8_t)(cb / 3u));
            px[i + 1] = border ? 255u : (checker ? cg : (uint8_t)(cg / 3u));
            px[i + 2] = border ? 255u : (checker ? cr : (uint8_t)(cr / 3u));
            px[i + 3] = 255u;
        }
    }
    [tex replaceRegion:MTLRegionMake2D(0, 0, (NSUInteger)w, (NSUInteger)h)
           mipmapLevel:0
             withBytes:px
           bytesPerRow:(NSUInteger)w * 4u];
    free(px);
    return tex;
}

static BOOL commitSync(id<MTLCommandBuffer> cb) {
    if (!cb) return NO;
    [cb commit];
    [cb waitUntilCompleted];
    return (cb.status != MTLCommandBufferStatusError);
}

static void pxAt(const uint8_t *rgba, uint32_t w, uint32_t x, uint32_t y, uint8_t out[4]) {
    size_t off = ((size_t)y * (size_t)w + (size_t)x) * 4u;
    out[0] = rgba[off + 0];
    out[1] = rgba[off + 1];
    out[2] = rgba[off + 2];
    out[3] = rgba[off + 3];
}

typedef struct {
    NSString *dumpDir;
    NSString *goldenDir;
    NSDictionary *goldenTests;
    uint32_t maxDelta;
    BOOL jsonMode;
    NSMutableArray<NSDictionary *> *records;
    int passedCount;
    int totalCount;
} SuiteCtx;

static void recordTestResult(SuiteCtx *ctx, NSString *name, const uint8_t *bgra,
                             uint32_t w, uint32_t h, BOOL selfOk, NSString *note) {
    ctx->totalCount++;
    const size_t pxCount = (size_t)w * (size_t)h;
    const size_t nBytes = pxCount * 4u;
    uint8_t *rgba = (uint8_t *)malloc(nBytes);
    vpr_bgra8_to_rgba8(bgra, rgba, pxCount);

    vpr_pixel_stats_t st;
    vpr_compute_pixel_stats(rgba, w, h, &st);

    BOOL ok = selfOk && (st.non_zero_rgb_pixels > 0u);
    uint32_t maxDelta = 0u;
    uint32_t diffPixels = 0u;
    NSString *goldenMode = @"none";

    if (ctx->dumpDir != nil) {
        NSString *rawPath = [NSString stringWithFormat:@"%@/%@.rgba8", ctx->dumpDir, name];
        NSData *rawData = [NSData dataWithBytes:rgba length:nBytes];
        [rawData writeToFile:rawPath atomically:YES];

        size_t ppmCap = 64u + pxCount * 3u;
        uint8_t *ppmBuf = (uint8_t *)malloc(ppmCap);
        size_t ppmLen = vpr_encode_ppm(rgba, w, h, ppmBuf, ppmCap);
        if (ppmLen > 0u) {
            NSString *ppmPath = [NSString stringWithFormat:@"%@/%@.ppm", ctx->dumpDir, name];
            [[NSData dataWithBytes:ppmBuf length:ppmLen] writeToFile:ppmPath atomically:YES];
        }
        free(ppmBuf);
    }

    if (ctx->goldenTests != nil) {
        NSDictionary *gRec = ctx->goldenTests[name];
        if (![gRec isKindOfClass:[NSDictionary class]]) {
            ok = NO;
            goldenMode = @"missing_in_golden";
        } else {
            NSString *gRawPath = ctx->goldenDir
                ? [NSString stringWithFormat:@"%@/%@.rgba8", ctx->goldenDir, name]
                : nil;
            NSData *gRaw = (gRawPath && [[NSFileManager defaultManager] fileExistsAtPath:gRawPath])
                ? [NSData dataWithContentsOfFile:gRawPath]
                : nil;
            if (gRaw && gRaw.length == nBytes) {
                vpr_diff_result_t dr;
                vpr_compare_rgba_buffers((const uint8_t *)gRaw.bytes, rgba, w, h, ctx->maxDelta, &dr);
                maxDelta = dr.max_channel_delta;
                diffPixels = dr.diff_pixels;
                goldenMode = @"pixel_exact_buffer";
                if (!dr.passed) {
                    ok = NO;
                }
            } else {
                vpr_pixel_stats_t gs;
                memset(&gs, 0, sizeof(gs));
                gs.width = [gRec[@"width"] unsignedIntValue];
                gs.height = [gRec[@"height"] unsignedIntValue];
                NSString *gCrcStr = gRec[@"crc32"];
                if ([gCrcStr isKindOfClass:[NSString class]]) {
                    gs.crc32 = (uint32_t)strtoul(gCrcStr.UTF8String, NULL, 16);
                }
                NSString *gSha = gRec[@"sha256"];
                if ([gSha isKindOfClass:[NSString class]]) {
                    snprintf(gs.sha256_hex, sizeof(gs.sha256_hex), "%s", gSha.UTF8String);
                }
                NSArray *gMin = gRec[@"min_rgba"];
                NSArray *gMax = gRec[@"max_rgba"];
                NSArray *gMean = gRec[@"mean_rgba"];
                for (int c = 0; c < 4; ++c) {
                    if ([gMin isKindOfClass:[NSArray class]] && gMin.count == 4)
                        gs.min_rgba[c] = (uint8_t)[gMin[(NSUInteger)c] unsignedIntValue];
                    if ([gMax isKindOfClass:[NSArray class]] && gMax.count == 4)
                        gs.max_rgba[c] = (uint8_t)[gMax[(NSUInteger)c] unsignedIntValue];
                    if ([gMean isKindOfClass:[NSArray class]] && gMean.count == 4)
                        gs.mean_rgba[c] = [gMean[(NSUInteger)c] doubleValue];
                }
                goldenMode = @"stats_fallback";
                if (!vpr_compare_stats_only(&gs, &st, ctx->maxDelta)) {
                    ok = NO;
                }
            }
        }
    }

    if (ok) {
        ctx->passedCount++;
    }

    NSString *crcHex = [NSString stringWithFormat:@"%08x", st.crc32];
    NSString *shaStr = [NSString stringWithUTF8String:st.sha256_hex];

    NSDictionary *entry = @{
        @"name": name,
        @"pass": @(ok),
        @"self_check": @(selfOk),
        @"width": @(w),
        @"height": @(h),
        @"crc32": crcHex,
        @"sha256": shaStr,
        @"non_zero_rgb_pixels": @(st.non_zero_rgb_pixels),
        @"min_rgba": @[@(st.min_rgba[0]), @(st.min_rgba[1]), @(st.min_rgba[2]), @(st.min_rgba[3])],
        @"max_rgba": @[@(st.max_rgba[0]), @(st.max_rgba[1]), @(st.max_rgba[2]), @(st.max_rgba[3])],
        @"mean_rgba": @[@(st.mean_rgba[0]), @(st.mean_rgba[1]), @(st.mean_rgba[2]), @(st.mean_rgba[3])],
        @"golden_mode": goldenMode,
        @"max_channel_delta": @(maxDelta),
        @"diff_pixels": @(diffPixels),
        @"note": note ?: @""
    };
    [ctx->records addObject:entry];

    if (!ctx->jsonMode) {
        printf("PIXEL_TEST %-28s: %s crc32=%s sha256=%.16s min=(%u,%u,%u,%u) max=(%u,%u,%u,%u) mean=(%.1f,%.1f,%.1f,%.1f) max_delta=%u %s\n",
               name.UTF8String,
               ok ? "PASS" : "FAIL",
               crcHex.UTF8String,
               st.sha256_hex,
               st.min_rgba[0], st.min_rgba[1], st.min_rgba[2], st.min_rgba[3],
               st.max_rgba[0], st.max_rgba[1], st.max_rgba[2], st.max_rgba[3],
               st.mean_rgba[0], st.mean_rgba[1], st.mean_rgba[2], st.mean_rgba[3],
               maxDelta,
               note ? note.UTF8String : "");
        fflush(stdout);
    }

    free(rgba);
}

static void printUsage(void) {
    printf("Usage: violin_pixel_regression [--dump-dir DIR] [--compare-golden FILE] [--max-delta N] [--json]\n");
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *dumpDir = nil;
        NSString *goldenFile = nil;
        uint32_t maxDelta = 2u;
        BOOL jsonMode = NO;

        for (int i = 1; i < argc; ++i) {
            if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
                printUsage();
                return 0;
            } else if (strcmp(argv[i], "--json") == 0) {
                jsonMode = YES;
            } else if (strcmp(argv[i], "--dump-dir") == 0 && i + 1 < argc) {
                dumpDir = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--compare-golden") == 0 && i + 1 < argc) {
                goldenFile = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--max-delta") == 0 && i + 1 < argc) {
                long v = strtol(argv[++i], NULL, 10);
                if (v < 0 || v > 255) {
                    fprintf(stderr, "Invalid --max-delta value\n");
                    return 2;
                }
                maxDelta = (uint32_t)v;
            } else {
                fprintf(stderr, "Unknown argument: %s\n", argv[i]);
                printUsage();
                return 2;
            }
        }

        if (dumpDir != nil) {
            NSError *dirErr = nil;
            [[NSFileManager defaultManager] createDirectoryAtPath:dumpDir
                                      withIntermediateDirectories:YES
                                                       attributes:nil
                                                            error:&dirErr];
        }

        NSMutableDictionary *goldenMap = nil;
        NSString *goldenDir = nil;
        if (goldenFile != nil) {
            NSData *gData = [NSData dataWithContentsOfFile:goldenFile];
            if (!gData) {
                fprintf(stderr, "ERROR: cannot read golden file: %s\n", goldenFile.UTF8String);
                return 2;
            }
            NSError *jErr = nil;
            id parsed = [NSJSONSerialization JSONObjectWithData:gData options:0 error:&jErr];
            if (![parsed isKindOfClass:[NSDictionary class]]) {
                fprintf(stderr, "ERROR: invalid golden JSON: %s\n", jErr.localizedDescription.UTF8String);
                return 2;
            }
            goldenMap = [NSMutableDictionary new];
            NSArray *tests = parsed[@"tests"];
            if ([tests isKindOfClass:[NSArray class]]) {
                for (NSDictionary *t in tests) {
                    if ([t isKindOfClass:[NSDictionary class]] && t[@"name"]) {
                        goldenMap[t[@"name"]] = t;
                    }
                }
            }
            goldenDir = [goldenFile stringByDeletingLastPathComponent];
        }

        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        if (!dev) {
            if (jsonMode) {
                printf("{\"tool\":\"violin_pixel_regression\",\"ok\":false,\"error\":\"No Metal device\"}\n");
            } else {
                fprintf(stderr, "ERROR: MTLCreateSystemDefaultDevice returned nil\n");
            }
            return 1;
        }

        if (!jsonMode) {
            printf("METAL_DEVICE: name=\"%s\" max_delta=%u\n", dev.name.UTF8String, maxDelta);
            fflush(stdout);
        }

        NSError *err = nil;
        id<MTLLibrary> lib = [dev newLibraryWithSource:kShaderSrc options:nil error:&err];
        if (!lib) {
            fprintf(stderr, "ERROR: Shader compile failed: %s\n", err.localizedDescription.UTF8String);
            return 1;
        }
        id<MTLCommandQueue> q = [dev newCommandQueue];
        if (!q) {
            fprintf(stderr, "ERROR: Failed to create MTLCommandQueue\n");
            return 1;
        }

        enum { REG_W = 128, REG_H = 128 };
        const uint32_t W = REG_W, H = REG_H;
        NSMutableData *buf = [NSMutableData dataWithLength:(NSUInteger)(W * H * 4u)];
        NSMutableData *rgbaScratch = [NSMutableData dataWithLength:(NSUInteger)(W * H * 4u)];
        uint8_t *rgbaTmp = (uint8_t *)rgbaScratch.mutableBytes;

        MTLSamplerDescriptor *nearSd = [MTLSamplerDescriptor new];
        nearSd.minFilter = MTLSamplerMinMagFilterNearest;
        nearSd.magFilter = MTLSamplerMinMagFilterNearest;
        id<MTLSamplerState> nearSamp = [dev newSamplerStateWithDescriptor:nearSd];

        SuiteCtx ctx;
        ctx.dumpDir = dumpDir;
        ctx.goldenDir = goldenDir;
        ctx.goldenTests = goldenMap;
        ctx.maxDelta = maxDelta;
        ctx.jsonMode = jsonMode;
        ctx.records = [NSMutableArray new];
        ctx.passedCount = 0;
        ctx.totalCount = 0;

        // 01_solid_gradient_bgra8
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_grad",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t tl[4], br[4];
            pxAt(rgbaTmp, W, 4, 4, tl);
            pxAt(rgbaTmp, W, W - 5, H - 5, br);
            BOOL selfOk = ok && (br[0] > tl[0] + 150) && (br[1] > tl[1] + 150) && (tl[2] > br[2] + 60);
            recordTestResult(&ctx, @"01_solid_gradient_bgra8", buf.bytes, W, H, selfOk, @"grad");
        }

        // 02_tex_sample_rgba8
        {
            id<MTLTexture> tex = makePatternTex(dev, 32, 32, 220, 140, 60);
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_tex_rgba",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc setFragmentTexture:tex atIndex:0];
            [enc setFragmentSamplerState:nearSamp atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            recordTestResult(&ctx, @"02_tex_sample_rgba8", buf.bytes, W, H, ok, @"rgba8_checker");
        }

        // 03_r8_mipmap_mask
        {
            MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatR8Unorm
                                                                                          width:64 height:64 mipmapped:YES];
            td.usage = MTLTextureUsageShaderRead;
            td.storageMode = MTLStorageModeShared;
            id<MTLTexture> r8 = [dev newTextureWithDescriptor:td];
            uint8_t maskData[64 * 64];
            for (int y = 0; y < 64; ++y) {
                for (int x = 0; x < 64; ++x) {
                    maskData[y * 64 + x] = (((x / 8) + (y / 8)) & 1) ? 240u : 40u;
                }
            }
            [r8 replaceRegion:MTLRegionMake2D(0, 0, 64, 64) mipmapLevel:0 withBytes:maskData bytesPerRow:64];

            MTLSamplerDescriptor *sd = [MTLSamplerDescriptor new];
            sd.minFilter = MTLSamplerMinMagFilterLinear;
            sd.magFilter = MTLSamplerMinMagFilterLinear;
            sd.mipFilter = MTLSamplerMipFilterLinear;
            id<MTLSamplerState> mipSamp = [dev newSamplerStateWithDescriptor:sd];

            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_tex_r8",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = [q commandBuffer];
            id<MTLBlitCommandEncoder> blit = [cb blitCommandEncoder];
            [blit generateMipmapsForTexture:r8];
            [blit endEncoding];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc setFragmentTexture:r8 atIndex:0];
            [enc setFragmentSamplerState:mipSamp atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            recordTestResult(&ctx, @"03_r8_mipmap_mask", buf.bytes, W, H, ok, @"r8_mip1");
        }

        // 04_quad_4x_nonaligned (16x16, 24x24, 32x32, 20x20 non-64px aligned textures)
        {
            id<MTLTexture> t0 = makePatternTex(dev, 16, 16, 240, 60, 50);
            id<MTLTexture> t1 = makePatternTex(dev, 24, 24, 50, 225, 75);
            id<MTLTexture> t2 = makePatternTex(dev, 32, 32, 60, 130, 245);
            id<MTLTexture> t3 = makePatternTex(dev, 20, 20, 235, 200, 45);

            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_quad_4x",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc setFragmentTexture:t0 atIndex:0];
            [enc setFragmentTexture:t1 atIndex:1];
            [enc setFragmentTexture:t2 atIndex:2];
            [enc setFragmentTexture:t3 atIndex:3];
            [enc setFragmentSamplerState:nearSamp atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            recordTestResult(&ctx, @"04_quad_4x_nonaligned", buf.bytes, W, H, ok, @"16_24_32_20");
        }

        // 05_triangle_raster
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_tri", @"f_tri_color",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            float zval = 0.0f;
            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].clearColor = MTLClearColorMake(0.08, 0.12, 0.22, 1.0);
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc setVertexBytes:&zval length:sizeof(zval) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t ctr[4], cor[4];
            pxAt(rgbaTmp, W, W / 2u, H / 2u, ctr);
            pxAt(rgbaTmp, W, 2u, 2u, cor);
            BOOL selfOk = ok && (ctr[0] > 210 && ctr[2] < 70) && (cor[2] > cor[0] + 15);
            recordTestResult(&ctx, @"05_triangle_raster", buf.bytes, W, H, selfOk, @"tri_1x");
        }

        // 06_fbfetch_multipass (attempts Metal [[color(0)]] FBFetch; falls back cleanly to 2-pass ping-pong + LoadActionLoad)
        {
            id<MTLTexture> rtA = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> p1 = makeRPS(dev, lib, @"v_quad", @"f_fbfetch_pass1",
                                                    MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            NSError *fbErr = nil;
            id<MTLLibrary> fbLib = [dev newLibraryWithSource:kFbFetchSrc options:nil error:&fbErr];
            id<MTLRenderPipelineState> pFb2 = nil;
            if (fbLib) {
                MTLRenderPipelineDescriptor *d = [MTLRenderPipelineDescriptor new];
                d.vertexFunction = [lib newFunctionWithName:@"v_quad"];
                d.fragmentFunction = [fbLib newFunctionWithName:@"f_fbfetch_pass2"];
                d.colorAttachments[0].pixelFormat = MTLPixelFormatBGRA8Unorm;
                pFb2 = [dev newRenderPipelineStateWithDescriptor:d error:&fbErr];
            }

            id<MTLTexture> finalRT = rtA;
            NSString *modeNote = @"fbfetch";
            BOOL ok = NO;
            if (pFb2 != nil) {
                id<MTLCommandBuffer> cb = [q commandBuffer];
                MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
                rpd.colorAttachments[0].texture = rtA;
                rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
                rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
                [enc setRenderPipelineState:p1];
                [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                [enc setRenderPipelineState:pFb2];
                [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                [enc endEncoding];
                ok = commitSync(cb);
            } else {
                modeNote = @"multipass_load_preserve";
                id<MTLTexture> rtB = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
                id<MTLRenderPipelineState> p2 = makeRPS(dev, lib, @"v_quad", @"f_multipass_pass2",
                                                        MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
                id<MTLCommandBuffer> cb = [q commandBuffer];
                // Pass 1 -> rtA
                MTLRenderPassDescriptor *rpd1 = [MTLRenderPassDescriptor renderPassDescriptor];
                rpd1.colorAttachments[0].texture = rtA;
                rpd1.colorAttachments[0].loadAction = MTLLoadActionClear;
                rpd1.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> e1 = [cb renderCommandEncoderWithDescriptor:rpd1];
                [e1 setRenderPipelineState:p1];
                [e1 drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                [e1 endEncoding];
                // Pass 2 reads rtA -> rtB
                MTLRenderPassDescriptor *rpd2 = [MTLRenderPassDescriptor renderPassDescriptor];
                rpd2.colorAttachments[0].texture = rtB;
                rpd2.colorAttachments[0].loadAction = MTLLoadActionClear;
                rpd2.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> e2 = [cb renderCommandEncoderWithDescriptor:rpd2];
                [e2 setRenderPipelineState:p2];
                [e2 setFragmentTexture:rtA atIndex:0];
                [e2 setFragmentSamplerState:nearSamp atIndex:0];
                [e2 drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                [e2 endEncoding];
                // Pass 3 exercises MTLLoadActionLoad preservation on rtB with zero overdraw
                MTLRenderPassDescriptor *rpd3 = [MTLRenderPassDescriptor renderPassDescriptor];
                rpd3.colorAttachments[0].texture = rtB;
                rpd3.colorAttachments[0].loadAction = MTLLoadActionLoad;
                rpd3.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> e3 = [cb renderCommandEncoderWithDescriptor:rpd3];
                [e3 endEncoding];
                ok = commitSync(cb);
                finalRT = rtB;
            }
            [finalRT getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t ctr[4];
            pxAt(rgbaTmp, W, W / 2u, H / 2u, ctr);
            BOOL selfOk = ok && (ctr[0] > 210 && ctr[1] > 180 && ctr[2] < 90);
            recordTestResult(&ctx, @"06_fbfetch_multipass", buf.bytes, W, H, selfOk, modeNote);
        }

        // 07_alpha_blending (SrcAlpha / OneMinusSrcAlpha overlapping red + 50% blue -> purple center)
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_rect", @"f_uniform_color",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, YES, &err);
            RectUniform uLeft = { { -1.0f, -1.0f, 0.35f, 1.0f }, { 1.0f, 0.0f, 0.0f, 1.0f }, 0.0f, {0, 0, 0} };
            RectUniform uRight = { { -0.35f, -1.0f, 1.0f, 1.0f }, { 0.0f, 0.0f, 1.0f, 0.5f }, 0.0f, {0, 0, 0} };

            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].clearColor = MTLClearColorMake(0.0, 0.0, 0.0, 1.0);
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            [enc setVertexBytes:&uLeft length:sizeof(uLeft) atIndex:0];
            [enc setFragmentBytes:&uLeft length:sizeof(uLeft) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc setVertexBytes:&uRight length:sizeof(uRight) atIndex:0];
            [enc setFragmentBytes:&uRight length:sizeof(uRight) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t pL[4], pM[4], pR[4];
            pxAt(rgbaTmp, W, 16u, H / 2u, pL);
            pxAt(rgbaTmp, W, W / 2u, H / 2u, pM);
            pxAt(rgbaTmp, W, W - 16u, H / 2u, pR);
            BOOL selfOk = ok && (pL[0] > 240 && pL[2] < 10)
                             && (pM[0] >= 115 && pM[0] <= 140 && pM[2] >= 115 && pM[2] <= 140)
                             && (pR[0] < 10 && pR[2] >= 115 && pR[2] <= 140);
            recordTestResult(&ctx, @"07_alpha_blending", buf.bytes, W, H, selfOk, @"src_alpha");
        }

        // 08_depth_test (near green tri z=0.25 drawn BEFORE far red quad z=0.75 -> center stays green)
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            MTLTextureDescriptor *dd = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatDepth32Float
                                                                                          width:W height:H mipmapped:NO];
            dd.usage = MTLTextureUsageRenderTarget;
            dd.storageMode = MTLStorageModePrivate;
            id<MTLTexture> depthTex = [dev newTextureWithDescriptor:dd];
            if (!depthTex) {
                dd.storageMode = MTLStorageModeShared;
                depthTex = [dev newTextureWithDescriptor:dd];
            }

            MTLDepthStencilDescriptor *dsd = [MTLDepthStencilDescriptor new];
            dsd.depthCompareFunction = MTLCompareFunctionLess;
            dsd.depthWriteEnabled = YES;
            id<MTLDepthStencilState> dss = [dev newDepthStencilStateWithDescriptor:dsd];

            id<MTLRenderPipelineState> pTri = makeRPS(dev, lib, @"v_tri", @"f_tri_green",
                                                      MTLPixelFormatBGRA8Unorm, MTLPixelFormatDepth32Float, NO, &err);
            id<MTLRenderPipelineState> pRect = makeRPS(dev, lib, @"v_rect", @"f_uniform_color",
                                                       MTLPixelFormatBGRA8Unorm, MTLPixelFormatDepth32Float, NO, &err);

            float zNear = 0.25f;
            RectUniform farQuad = { { -1.0f, -1.0f, 1.0f, 1.0f }, { 0.85f, 0.15f, 0.15f, 1.0f }, 0.75f, {0, 0, 0} };

            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].clearColor = MTLClearColorMake(0.05, 0.05, 0.1, 1.0);
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            rpd.depthAttachment.texture = depthTex;
            rpd.depthAttachment.loadAction = MTLLoadActionClear;
            rpd.depthAttachment.clearDepth = 1.0;
            rpd.depthAttachment.storeAction = MTLStoreActionDontCare;

            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setDepthStencilState:dss];
            [enc setRenderPipelineState:pTri];
            [enc setVertexBytes:&zNear length:sizeof(zNear) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
            [enc setRenderPipelineState:pRect];
            [enc setVertexBytes:&farQuad length:sizeof(farQuad) atIndex:0];
            [enc setFragmentBytes:&farQuad length:sizeof(farQuad) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t ctr[4], cor[4];
            pxAt(rgbaTmp, W, W / 2u, H / 2u, ctr);
            pxAt(rgbaTmp, W, 4u, 4u, cor);
            BOOL selfOk = ok && (ctr[1] > 180 && ctr[0] < 80) && (cor[0] > 180 && cor[1] < 80);
            recordTestResult(&ctx, @"08_depth_test", buf.bytes, W, H, selfOk, @"depth32f_less");
        }

        // 09_scissor_viewport (4 viewports + central 64x64 yellow scissor box)
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_rect", @"f_uniform_color",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            const float cols[4][4] = {
                { 0.80f, 0.15f, 0.15f, 1.0f },
                { 0.15f, 0.75f, 0.25f, 1.0f },
                { 0.15f, 0.30f, 0.85f, 1.0f },
                { 0.65f, 0.20f, 0.75f, 1.0f },
            };
            id<MTLCommandBuffer> cb = [q commandBuffer];
            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
            [enc setRenderPipelineState:pso];
            for (int qidx = 0; qidx < 4; ++qidx) {
                double ox = (qidx & 1) ? (double)(W / 2u) : 0.0;
                double oy = (qidx >= 2) ? (double)(H / 2u) : 0.0;
                MTLViewport vp = { ox, oy, (double)(W / 2u), (double)(H / 2u), 0.0, 1.0 };
                [enc setViewport:vp];
                RectUniform u = { { -1.0f, -1.0f, 1.0f, 1.0f },
                                  { cols[qidx][0], cols[qidx][1], cols[qidx][2], 1.0f }, 0.0f, {0, 0, 0} };
                [enc setVertexBytes:&u length:sizeof(u) atIndex:0];
                [enc setFragmentBytes:&u length:sizeof(u) atIndex:0];
                [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            }
            MTLViewport fullVp = { 0.0, 0.0, (double)W, (double)H, 0.0, 1.0 };
            MTLScissorRect sc = { 32u, 32u, 64u, 64u };
            [enc setViewport:fullVp];
            [enc setScissorRect:sc];
            RectUniform uYel = { { -1.0f, -1.0f, 1.0f, 1.0f }, { 0.98f, 0.92f, 0.10f, 1.0f }, 0.0f, {0, 0, 0} };
            [enc setVertexBytes:&uYel length:sizeof(uYel) atIndex:0];
            [enc setFragmentBytes:&uYel length:sizeof(uYel) atIndex:0];
            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [enc endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            vpr_bgra8_to_rgba8((const uint8_t *)buf.bytes, rgbaTmp, W * H);
            uint8_t ctr[4], tl[4], tr[4], bl[4];
            pxAt(rgbaTmp, W, W / 2u, H / 2u, ctr);
            pxAt(rgbaTmp, W, 10u, 10u, tl);
            pxAt(rgbaTmp, W, W - 10u, 10u, tr);
            pxAt(rgbaTmp, W, 10u, H - 10u, bl);
            BOOL selfOk = ok && (ctr[0] > 230 && ctr[1] > 210 && ctr[2] < 50)
                             && (tl[0] > 180 && tl[1] < 80)
                             && (tr[1] > 160 && tr[0] < 80)
                             && (bl[2] > 180 && bl[0] < 80);
            recordTestResult(&ctx, @"09_scissor_viewport", buf.bytes, W, H, selfOk, @"4vp_scissor64");
        }

        // 10_compute_to_render (k_tgmem compute write -> fragment sample in same CB)
        {
            id<MTLTexture> compTex = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLFunction> kf = [lib newFunctionWithName:@"k_tgmem"];
            id<MTLComputePipelineState> cps = [dev newComputePipelineStateWithFunction:kf error:&err];
            id<MTLRenderPipelineState> rps = makeRPS(dev, lib, @"v_quad", @"f_tex_rgba",
                                                     MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = [q commandBuffer];
            id<MTLComputeCommandEncoder> ce = [cb computeCommandEncoder];
            [ce setComputePipelineState:cps];
            [ce setTexture:compTex atIndex:0];
            [ce dispatchThreadgroups:MTLSizeMake(W / 8u, H / 8u, 1) threadsPerThreadgroup:MTLSizeMake(8, 8, 1)];
            [ce endEncoding];

            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
            rpd.colorAttachments[0].texture = rt;
            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
            id<MTLRenderCommandEncoder> re = [cb renderCommandEncoderWithDescriptor:rpd];
            [re setRenderPipelineState:rps];
            [re setFragmentTexture:compTex atIndex:0];
            [re setFragmentSamplerState:nearSamp atIndex:0];
            [re drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
            [re endEncoding];
            BOOL ok = commitSync(cb);
            [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
            recordTestResult(&ctx, @"10_compute_to_render", buf.bytes, W, H, ok, @"tgmem_to_frag");
        }

        // 11_coreimage_blur_colormatrix (CIContext on Metal: CIGaussianBlur + CIColorMatrix)
        {
            BOOL ok = NO;
            NSString *note = @"ci_blur_cmat";
            memset(buf.mutableBytes, 0, W * H * 4u);

            // Preflight IOSurface allocation (CoreImage Metal backend uses IOSurfaceRootUserClient;
            // failing early avoids a NULL deref inside CI::Context::recursive_render if MACF denies it).
            NSDictionary *probeProps = @{
                (id)kIOSurfaceWidth: @4,
                (id)kIOSurfaceHeight: @4,
                (id)kIOSurfaceBytesPerElement: @4,
                (id)kIOSurfaceBytesPerRow: @16,
                (id)kIOSurfacePixelFormat: @((uint32_t)'BGRA')
            };
            IOSurfaceRef probeSurf = IOSurfaceCreate((__bridge CFDictionaryRef)probeProps);
            if (probeSurf == NULL) {
                note = @"iosurface_macf_denied";
            } else {
                CFRelease(probeSurf);
                CIContext *cictx = [CIContext contextWithMTLDevice:dev];
                CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
                if (!cictx) {
                    note = @"ci_context_nil";
                } else if (!cs) {
                    note = @"ci_colorspace_nil";
                } else {
                    @try {
                        CIColor *bgCol = [CIColor colorWithRed:0.12 green:0.45 blue:0.88 alpha:1.0];
                        CIImage *bg = bgCol ? [[CIImage imageWithColor:bgCol] imageByCroppingToRect:CGRectMake(0, 0, W, H)] : nil;
                        CIColor *fgCol = [CIColor colorWithRed:0.95 green:0.95 blue:0.98 alpha:1.0];
                        CIImage *fg = fgCol ? [[CIImage imageWithColor:fgCol] imageByCroppingToRect:CGRectMake(28, 28, 72, 72)] : nil;
                        CIFilter *blur = fg ? [CIFilter filterWithName:@"CIGaussianBlur"
                                                         keysAndValues:kCIInputImageKey, fg, kCIInputRadiusKey, @6.0, nil] : nil;
                        CIImage *blurOut = blur ? blur.outputImage : nil;
                        CIFilter *cmat = blurOut ? [CIFilter filterWithName:@"CIColorMatrix"
                                                              keysAndValues:
                                                                  kCIInputImageKey, blurOut,
                                                                  @"inputRVector", [CIVector vectorWithX:1.0 Y:0.05 Z:0.0 W:0.0],
                                                                  @"inputGVector", [CIVector vectorWithX:0.0 Y:0.92 Z:0.05 W:0.0],
                                                                  @"inputBVector", [CIVector vectorWithX:0.0 Y:0.0 Z:0.85 W:0.0],
                                                                  nil] : nil;
                        CIImage *cmatOut = cmat ? cmat.outputImage : nil;
                        CIImage *comp = (cmatOut && bg)
                            ? [[cmatOut imageByCompositingOverImage:bg] imageByCroppingToRect:CGRectMake(0, 0, W, H)]
                            : nil;
                        if (!comp) {
                            note = @"ci_filter_chain_nil";
                        } else {
                            [cictx render:comp
                                 toBitmap:buf.mutableBytes
                                 rowBytes:(NSInteger)(W * 4u)
                                   bounds:CGRectMake(0, 0, W, H)
                                   format:kCIFormatBGRA8
                               colorSpace:cs];
                            ok = YES;
                        }
                    } @catch (NSException *ex) {
                        ok = NO;
                        note = [NSString stringWithFormat:@"ci_exception:%@", ex.name ?: @"unknown"];
                    }
                }
                if (cs) {
                    CGColorSpaceRelease(cs);
                }
            }
            recordTestResult(&ctx, @"11_coreimage_blur_colormatrix", buf.bytes, W, H, ok, note);
        }

        // 12_iosurface_roundtrip (CPU -> IOSurface src -> Metal sample -> Metal RT IOSurface dst -> CPU readback)
        {
            const uint32_t SW = 32u, SH = 32u;
            NSDictionary *srcProps = @{
                (id)kIOSurfaceWidth: @(SW),
                (id)kIOSurfaceHeight: @(SH),
                (id)kIOSurfaceBytesPerElement: @4,
                (id)kIOSurfaceBytesPerRow: @(SW * 4u),
                (id)kIOSurfacePixelFormat: @((uint32_t)'BGRA')
            };
            NSDictionary *dstProps = @{
                (id)kIOSurfaceWidth: @(W),
                (id)kIOSurfaceHeight: @(H),
                (id)kIOSurfaceBytesPerElement: @4,
                (id)kIOSurfaceBytesPerRow: @(W * 4u),
                (id)kIOSurfacePixelFormat: @((uint32_t)'BGRA')
            };
            IOSurfaceRef srcSurf = IOSurfaceCreate((__bridge CFDictionaryRef)srcProps);
            IOSurfaceRef dstSurf = IOSurfaceCreate((__bridge CFDictionaryRef)dstProps);
            BOOL ok = NO;
            NSString *note = @"iosurf_src_dst";
            memset(buf.mutableBytes, 0, W * H * 4u);
            if (!srcSurf || !dstSurf) {
                note = @"iosurf_create_nil";
            } else {
                IOSurfaceLock(srcSurf, 0, NULL);
                uint8_t *sp = (uint8_t *)IOSurfaceGetBaseAddress(srcSurf);
                size_t sbpr = IOSurfaceGetBytesPerRow(srcSurf);
                BOOL srcMapped = (sp != NULL && sbpr >= (size_t)SW * 4u);
                if (srcMapped) {
                    for (uint32_t y = 0u; y < SH; ++y) {
                        for (uint32_t x = 0u; x < SW; ++x) {
                            uint8_t *px = sp + y * sbpr + x * 4u;
                            px[0] = (uint8_t)((x * 8u) & 0xFFu);
                            px[1] = (uint8_t)((y * 8u) & 0xFFu);
                            px[2] = (uint8_t)(((x ^ y) * 8u) & 0xFFu);
                            px[3] = 255u;
                        }
                    }
                }
                IOSurfaceUnlock(srcSurf, 0, NULL);

                if (!srcMapped) {
                    note = @"iosurf_src_base_nil";
                } else {
                    MTLTextureDescriptor *std = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                                   width:SW height:SH mipmapped:NO];
                    std.usage = MTLTextureUsageShaderRead;
                    id<MTLTexture> sTex = [dev newTextureWithDescriptor:std iosurface:srcSurf plane:0];

                    MTLTextureDescriptor *dtd = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                                   width:W height:H mipmapped:NO];
                    dtd.usage = MTLTextureUsageRenderTarget | MTLTextureUsageShaderRead;
                    id<MTLTexture> dTex = [dev newTextureWithDescriptor:dtd iosurface:dstSurf plane:0];

                    id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_tex_rgba",
                                                             MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
                    id<MTLCommandBuffer> cb = (sTex && dTex && pso) ? [q commandBuffer] : nil;
                    id<MTLRenderCommandEncoder> enc = nil;
                    if (!sTex || !dTex) {
                        note = @"iosurf_mtl_tex_nil";
                    } else if (!pso) {
                        note = @"iosurf_pso_nil";
                    } else if (!cb) {
                        note = @"iosurf_cb_nil";
                    } else {
                        MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
                        rpd.colorAttachments[0].texture = dTex;
                        rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
                        rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
                        enc = [cb renderCommandEncoderWithDescriptor:rpd];
                        if (!enc) {
                            note = @"iosurf_enc_nil";
                        } else {
                            [enc setRenderPipelineState:pso];
                            [enc setFragmentTexture:sTex atIndex:0];
                            [enc setFragmentSamplerState:nearSamp atIndex:0];
                            [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                            [enc endEncoding];
                            if (!commitSync(cb)) {
                                note = @"iosurf_commit_err";
                            } else {
                                IOSurfaceLock(dstSurf, kIOSurfaceLockReadOnly, NULL);
                                const uint8_t *dp = (const uint8_t *)IOSurfaceGetBaseAddress(dstSurf);
                                size_t dbpr = IOSurfaceGetBytesPerRow(dstSurf);
                                if (dp != NULL && dbpr >= (size_t)W * 4u) {
                                    uint8_t *dstOut = (uint8_t *)buf.mutableBytes;
                                    for (uint32_t y = 0u; y < H; ++y) {
                                        memcpy(dstOut + (size_t)y * W * 4u, dp + (size_t)y * dbpr, W * 4u);
                                    }
                                    ok = YES;
                                } else {
                                    note = @"iosurf_dst_base_nil";
                                }
                                IOSurfaceUnlock(dstSurf, kIOSurfaceLockReadOnly, NULL);
                            }
                        }
                    }
                }
            }
            if (srcSurf) CFRelease(srcSurf);
            if (dstSurf) CFRelease(dstSurf);
            recordTestResult(&ctx, @"12_iosurface_roundtrip", buf.bytes, W, H, ok, note);
        }

        // 13_carenderer_layers (QuartzCore CARenderer + CALayer + CAGradientLayer -> Metal texture)
        {
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            CGColorSpaceRef cs = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
            BOOL ok = NO;
            NSString *note = @"ca_grad_badge";
            memset(buf.mutableBytes, 0, W * H * 4u);

            if (!rt) {
                note = @"ca_rt_nil";
            } else if (!cs) {
                note = @"ca_colorspace_nil";
            } else {
                NSDictionary *opts = @{
                    kCARendererMetalCommandQueue: q,
                    kCARendererColorSpace: (__bridge id)cs
                };
                CARenderer *renderer = [CARenderer rendererWithMTLTexture:rt options:opts];
                if (!renderer) {
                    note = @"ca_renderer_nil";
                } else {
                    CGFloat bgC[4] = { 0.12, 0.16, 0.24, 1.0 };
                    CGFloat g1[4] = { 0.95, 0.35, 0.25, 1.0 };
                    CGFloat g2[4] = { 0.20, 0.72, 0.95, 1.0 };
                    CGFloat bC[4] = { 0.98, 0.88, 0.22, 1.0 };
                    CGColorRef bgRef = CGColorCreate(cs, bgC);
                    CGColorRef g1Ref = CGColorCreate(cs, g1);
                    CGColorRef g2Ref = CGColorCreate(cs, g2);
                    CGColorRef bRef = CGColorCreate(cs, bC);

                    if (!bgRef || !g1Ref || !g2Ref || !bRef) {
                        note = @"ca_cgcolor_nil";
                    } else {
                        @try {
                            [CATransaction begin];
                            [CATransaction setDisableActions:YES];

                            CALayer *root = [CALayer layer];
                            root.frame = CGRectMake(0, 0, W, H);
                            root.contentsScale = 1.0;
                            root.backgroundColor = bgRef;

                            CAGradientLayer *grad = [CAGradientLayer layer];
                            grad.frame = CGRectMake(16, 16, 96, 96);
                            grad.contentsScale = 1.0;
                            grad.cornerRadius = 18.0;
                            grad.colors = @[(__bridge id)g1Ref, (__bridge id)g2Ref];
                            [root addSublayer:grad];

                            CALayer *badge = [CALayer layer];
                            badge.frame = CGRectMake(44, 44, 40, 40);
                            badge.contentsScale = 1.0;
                            badge.cornerRadius = 8.0;
                            badge.backgroundColor = bRef;
                            [root addSublayer:badge];

                            renderer.layer = root;
                            renderer.bounds = CGRectMake(0, 0, W, H);

                            [CATransaction commit];
                            [CATransaction flush];

                            CFTimeInterval frameTime = CACurrentMediaTime();
                            [renderer beginFrameAtTime:frameTime timeStamp:NULL];
                            [renderer addUpdateRect:renderer.bounds];
                            [renderer render];
                            [renderer endFrame];

                            // Fence on the shared queue so CARenderer's committed CB finishes before CPU readback
                            id<MTLCommandBuffer> fenceCb = [q commandBuffer];
                            if (!commitSync(fenceCb)) {
                                note = @"ca_fence_commit_err";
                            } else {
                                [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
                                ok = YES;
                            }
                        } @catch (NSException *ex) {
                            ok = NO;
                            note = [NSString stringWithFormat:@"ca_exception:%@", ex.name ?: @"unknown"];
                        }
                    }
                    if (bgRef) CGColorRelease(bgRef);
                    if (g1Ref) CGColorRelease(g1Ref);
                    if (g2Ref) CGColorRelease(g2Ref);
                    if (bRef) CGColorRelease(bRef);
                }
            }
            if (cs) CGColorSpaceRelease(cs);
            recordTestResult(&ctx, @"13_carenderer_layers", buf.bytes, W, H, ok, note);
        }

        // 14_blit_and_nocopy_b2t (non-page-aligned newBufferWithBytesNoCopy -> Private b2t -> t2t blit -> render)
        {
            const uint32_t SW = 32u, SH = 32u;
            const size_t pageSz = 16384u;
            uint8_t *rawMem = NULL;
            BOOL ok = NO;
            NSString *note = @"nocopy_b2t_t2t";
            memset(buf.mutableBytes, 0, W * H * 4u);

            if (posix_memalign((void **)&rawMem, pageSz, pageSz * 2u) != 0 || rawMem == NULL) {
                note = @"nocopy_alloc_fail";
            } else {
                memset(rawMem, 0xAA, pageSz * 2u);
                uint8_t *subPtr = rawMem + 1024u;
                for (uint32_t y = 0u; y < SH; ++y) {
                    for (uint32_t x = 0u; x < SW; ++x) {
                        size_t i = ((size_t)y * SW + x) * 4u;
                        bool box = (x >= 4u && x < 28u && y >= 4u && y < 28u);
                        subPtr[i + 0] = box ? 240u : 30u;
                        subPtr[i + 1] = box ? 110u : 30u;
                        subPtr[i + 2] = box ? 30u  : 200u;
                        subPtr[i + 3] = 255u;
                    }
                }
                id<MTLBuffer> ncbuf = [dev newBufferWithBytesNoCopy:subPtr
                                                             length:SW * SH * 4u
                                                            options:MTLResourceStorageModeShared
                                                        deallocator:^(void *ptr, NSUInteger len) {
                                                            (void)ptr; (void)len;
                                                            free(rawMem);
                                                        }];
                if (!ncbuf) {
                    free(rawMem);
                    note = @"nocopy_buf_nil";
                } else {
                    MTLTextureDescriptor *td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                                  width:SW height:SH mipmapped:NO];
                    td.storageMode = MTLStorageModePrivate;
                    td.usage = MTLTextureUsageShaderRead | MTLTextureUsageRenderTarget;
                    id<MTLTexture> ptexA = [dev newTextureWithDescriptor:td];
                    id<MTLTexture> ptexB = [dev newTextureWithDescriptor:td];
                    if (!ptexA || !ptexB) {
                        td.storageMode = MTLStorageModeShared;
                        ptexA = [dev newTextureWithDescriptor:td];
                        ptexB = [dev newTextureWithDescriptor:td];
                    }
                    id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
                    id<MTLRenderPipelineState> pso = makeRPS(dev, lib, @"v_quad", @"f_tex_rgba",
                                                             MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
                    id<MTLCommandBuffer> cb = (ptexA && ptexB && rt && pso) ? [q commandBuffer] : nil;
                    if (!ptexA || !ptexB || !rt) {
                        note = @"nocopy_tex_nil";
                    } else if (!pso) {
                        note = @"nocopy_pso_nil";
                    } else if (!cb) {
                        note = @"nocopy_cb_nil";
                    } else {
                        id<MTLBlitCommandEncoder> blit = [cb blitCommandEncoder];
                        if (!blit) {
                            note = @"nocopy_blit_enc_nil";
                        } else {
                            [blit copyFromBuffer:ncbuf sourceOffset:0 sourceBytesPerRow:SW * 4u sourceBytesPerImage:SW * SH * 4u
                                      sourceSize:MTLSizeMake(SW, SH, 1) toTexture:ptexA destinationSlice:0 destinationLevel:0
                               destinationOrigin:MTLOriginMake(0, 0, 0)];
                            [blit copyFromTexture:ptexA sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0, 0, 0)
                                       sourceSize:MTLSizeMake(SW, SH, 1) toTexture:ptexB destinationSlice:0 destinationLevel:0
                                destinationOrigin:MTLOriginMake(0, 0, 0)];
                            [blit endEncoding];
                            MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
                            rpd.colorAttachments[0].texture = rt;
                            rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
                            rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
                            id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
                            if (!enc) {
                                note = @"nocopy_render_enc_nil";
                            } else {
                                [enc setRenderPipelineState:pso];
                                [enc setFragmentTexture:ptexB atIndex:0];
                                [enc setFragmentSamplerState:nearSamp atIndex:0];
                                [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                                [enc endEncoding];
                                ok = commitSync(cb);
                                if (!ok) {
                                    note = @"nocopy_commit_err";
                                } else {
                                    [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
                                }
                            }
                        }
                    }
                }
            }
            recordTestResult(&ctx, @"14_blit_and_nocopy_b2t", buf.bytes, W, H, ok, note);
        }

        // 15_pso_switch_prefetch (textured PSO_A -> untextured PSO_B -> textured PSO_A state preservation)
        {
            id<MTLTexture> tex = makePatternTex(dev, 32, 32, 70, 210, 240);
            id<MTLTexture> rt = makeRT(dev, W, H, MTLPixelFormatBGRA8Unorm);
            id<MTLRenderPipelineState> psoTex = makeRPS(dev, lib, @"v_rect", @"f_tex_rgba",
                                                        MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLRenderPipelineState> psoGrad = makeRPS(dev, lib, @"v_rect", @"f_grad",
                                                         MTLPixelFormatBGRA8Unorm, MTLPixelFormatInvalid, NO, &err);
            id<MTLCommandBuffer> cb = (tex && rt && psoTex && psoGrad) ? [q commandBuffer] : nil;
            BOOL ok = NO;
            NSString *note = @"pso_a_b_a";
            memset(buf.mutableBytes, 0, W * H * 4u);

            if (!tex || !rt) {
                note = @"pso_tex_nil";
            } else if (!psoTex || !psoGrad) {
                note = @"pso_state_nil";
            } else if (!cb) {
                note = @"pso_cb_nil";
            } else {
                MTLRenderPassDescriptor *rpd = [MTLRenderPassDescriptor renderPassDescriptor];
                rpd.colorAttachments[0].texture = rt;
                rpd.colorAttachments[0].loadAction = MTLLoadActionClear;
                rpd.colorAttachments[0].storeAction = MTLStoreActionStore;
                id<MTLRenderCommandEncoder> enc = [cb renderCommandEncoderWithDescriptor:rpd];
                if (!enc) {
                    note = @"pso_enc_nil";
                } else {
                    [enc setFragmentTexture:tex atIndex:0];
                    [enc setFragmentSamplerState:nearSamp atIndex:0];
                    for (int row = 0; row < 4; ++row) {
                        float y0 = -1.0f + (float)row * 0.5f;
                        float y1 = y0 + 0.5f;
                        RectUniform uL = { { -1.0f, y0, -0.33f, y1 }, {0, 0, 0, 1}, 0.0f, {0, 0, 0} };
                        RectUniform uM = { { -0.33f, y0, 0.33f, y1 }, {0, 0, 0, 1}, 0.0f, {0, 0, 0} };
                        RectUniform uR = { {  0.33f, y0, 1.00f, y1 }, {0, 0, 0, 1}, 0.0f, {0, 0, 0} };
                        [enc setRenderPipelineState:psoTex];
                        [enc setVertexBytes:&uL length:sizeof(uL) atIndex:0];
                        [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                        [enc setRenderPipelineState:psoGrad];
                        [enc setVertexBytes:&uM length:sizeof(uM) atIndex:0];
                        [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                        [enc setRenderPipelineState:psoTex];
                        [enc setVertexBytes:&uR length:sizeof(uR) atIndex:0];
                        [enc drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:6];
                    }
                    [enc endEncoding];
                    ok = commitSync(cb);
                    if (!ok) {
                        note = @"pso_commit_err";
                    } else {
                        [rt getBytes:buf.mutableBytes bytesPerRow:W * 4u fromRegion:MTLRegionMake2D(0, 0, W, H) mipmapLevel:0];
                    }
                }
            }
            recordTestResult(&ctx, @"15_pso_switch_prefetch", buf.bytes, W, H, ok, note);
        }

        BOOL allPass = (ctx.passedCount == ctx.totalCount && ctx.totalCount > 0);
        NSDictionary *report = @{
            @"tool": @"violin_pixel_regression",
            @"device": dev.name ?: @"unknown",
            @"max_delta_threshold": @(maxDelta),
            @"passed": @(ctx.passedCount),
            @"total": @(ctx.totalCount),
            @"all_pass": @(allPass),
            @"tests": ctx.records
        };

        NSError *serErr = nil;
        NSData *jsonData = [NSJSONSerialization dataWithJSONObject:report
                                                           options:NSJSONWritingPrettyPrinted | NSJSONWritingSortedKeys
                                                             error:&serErr];
        if (dumpDir != nil && jsonData != nil) {
            NSString *repPath = [NSString stringWithFormat:@"%@/golden.json", dumpDir];
            [jsonData writeToFile:repPath atomically:YES];
        }

        if (jsonMode) {
            if (jsonData) {
                fwrite(jsonData.bytes, 1, jsonData.length, stdout);
                fputc('\n', stdout);
            }
        } else {
            printf("BENCH_PIXEL_REGRESSION: %d/%d %s (max_delta_threshold=%u)\n",
                   ctx.passedCount, ctx.totalCount, allPass ? "PASS" : "FAIL", maxDelta);
            fflush(stdout);
        }

        return allPass ? 0 : 1;
    }
}
