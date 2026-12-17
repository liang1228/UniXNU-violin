/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * vt_d5500_probe.c — Standalone arm64e userspace verification tool for
 * XRING O1 VC9000D AppleD5500 hardware H.264 + HEVC (Main 8-bit NV12 &
 * Main10 10-bit P010LE) VideoToolbox decoder on iPadOS 27.0.1 (24A446).
 *
 * Links ONLY public Apple frameworks:
 *   VideoToolbox, CoreMedia, CoreVideo, IOSurface, IOKit, CoreFoundation
 * ZERO PrivateFrameworks, ZERO UBSan, clean-room BSD-2-Clause-Patent.
 *
 * Usage:
 *   vt_d5500_probe                  # Run --abi, --vt (HW required), and --av1
 *   vt_d5500_probe --abi            # Direct IOKit AppleD5500 UserClient ABI test
 *   vt_d5500_probe --vt             # VideoToolbox HW H.264 + HEVC 8b/10b CRC test
 *   vt_d5500_probe --av1            # VideoToolbox AV1 Main 8-bit CRC test (AV1SW+Metal)
 *   vt_d5500_probe --allow-sw       # Allow SW VT fallback (for golden comparison)
 *   vt_d5500_probe --codec h264|hevc# Filter VT test by codec
 *   vt_d5500_probe --clip NAME      # Filter VT test to one clip name
 *   vt_d5500_probe --fail-fast      # Stop VT loop on first clip failure
 *   vt_d5500_probe --error-recover  # Inject corrupt CABAC slice then verify HW recovers
 */

#include <CoreFoundation/CoreFoundation.h>
#include <CoreMedia/CoreMedia.h>
#include <CoreVideo/CoreVideo.h>
#include <IOKit/IOKitLib.h>
#include <VideoToolbox/VideoToolbox.h>

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "XringD5500AbiCore.h"
#include "XringH264TestVectors.h"
#include "XringHevcTestVectors.h"
#include "XringBframeTestVectors.h"

#define XRING_CODEC_AV1 ((CMVideoCodecType)0x61763031u) /* 'av01' */

#if defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE
extern const CFStringRef kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder;
extern const CFStringRef kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder;
extern const CFStringRef kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder;
#endif

/* ============================================================================
 * 1. IEEE 802.3 CRC-32 (Matches FFmpeg / zlib.crc32 / xring_vdec_crc32_ieee)
 * ============================================================================ */

static uint32_t crc32_update(uint32_t crc, const uint8_t *buf, size_t len)
{
    uint32_t c = ~crc;
    for (size_t i = 0u; i < len; ++i) {
        c ^= (uint32_t)buf[i];
        for (int b = 0; b < 8; ++b) {
            uint32_t mask = (uint32_t)-(int32_t)(c & 1u);
            c = (c >> 1) ^ (0xEDB88320u & mask);
        }
    }
    return ~c;
}

static uint32_t rd_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static bool buffer_has_nonzero_nonpoison(const uint8_t *base, size_t stride,
                                         size_t rowBytes, size_t rows)
{
    bool anyNonZero = false;
    bool allDeadbeef = (rowBytes >= 4u && rows >= 1u);
    for (size_t r = 0u; r < rows; ++r) {
        const uint8_t *rp = base + r * stride;
        for (size_t c = 0u; c < rowBytes; ++c) {
            if (rp[c] != 0u) {
                anyNonZero = true;
            }
        }
        if (allDeadbeef) {
            for (size_t c = 0u; c + 4u <= rowBytes; c += 4u) {
                if (rd_le32(rp + c) != 0xDEADBEEFu) {
                    allDeadbeef = false;
                    break;
                }
            }
        }
    }
    return anyNonZero && !allDeadbeef;
}

static void fourcc_to_str(OSType fmt, char out[5])
{
    out[0] = (char)((fmt >> 24) & 0xFFu);
    out[1] = (char)((fmt >> 16) & 0xFFu);
    out[2] = (char)((fmt >> 8) & 0xFFu);
    out[3] = (char)(fmt & 0xFFu);
    out[4] = '\0';
}

/* ============================================================================
 * 2. Direct IOKit AppleD5500 UserClient ABI Smoke Test (--abi)
 * ============================================================================ */

static int run_abi_probe(void)
{
    printf("[VT_PROBE] === Direct IOKit AppleD5500 ABI Smoke Test ===\n");

    CFMutableDictionaryRef match = IOServiceMatching("AppleD5500");
    if (!match) {
        fprintf(stderr, "[VT_PROBE] FAIL: IOServiceMatching(\"AppleD5500\") returned NULL\n");
        return 1;
    }

    io_service_t svc = IOServiceGetMatchingService(MACH_PORT_NULL, match);
    if (svc == IO_OBJECT_NULL) {
        fprintf(stderr, "[VT_PROBE] FAIL: AppleD5500 service not published (is vcodec.d5500=1 set?)\n");
        return 1;
    }

    /* Verify HEVCSupported == true policy (vcodec@2.1 Slice 2B) */
    CFTypeRef hevcProp = IORegistryEntryCreateCFProperty(svc, CFSTR("HEVCSupported"),
                                                         kCFAllocatorDefault, 0);
    bool hevcTrue = (hevcProp == kCFBooleanTrue);
    printf("[VT_PROBE] IOReg AppleD5500 found: HEVCSupported=%s\n",
           hevcTrue ? "true (OK)" : (hevcProp == kCFBooleanFalse ? "false (UNEXPECTED)" : "missing"));
    if (hevcProp) CFRelease(hevcProp);
    if (!hevcTrue) {
        IOObjectRelease(svc);
        return 1;
    }

    io_connect_t conn = IO_OBJECT_NULL;
    kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 1u, &conn);
    IOObjectRelease(svc);
    if (kr != KERN_SUCCESS || conn == IO_OBJECT_NULL) {
        fprintf(stderr, "[VT_PROBE] FAIL: IOServiceOpen(AppleD5500, type=1) kr=0x%x\n", (unsigned)kr);
        return 1;
    }

    int fail = 0;

    /* Selector 0: Reject unknown codec=4 cleanly with kIOReturnUnsupported */
    {
        struct XringD5500CreateIn badIn;
        struct XringD5500CreateOut badOut;
        size_t badOutSz = sizeof(badOut);
        memset(&badIn, 0, sizeof(badIn));
        memset(&badOut, 0, sizeof(badOut));
        badIn.width = 64u;
        badIn.height = 64u;
        badIn.codec = 4u;
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_CREATE_DECODER,
                                       &badIn, sizeof(badIn), &badOut, &badOutSz);
        if (kr != kIOReturnUnsupported) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel0 codec=4 expected kIOReturnUnsupported, got 0x%x\n",
                    (unsigned)kr);
            fail = 1;
        } else {
            printf("[VT_PROBE] sel0 unknown codec=4 reject PASS (kIOReturnUnsupported)\n");
        }
    }

    /* Selector 0: CreateDecoder H.264 (0x110 -> 0x48, codec=2) + DestroyDecoder */
    {
        struct XringD5500CreateIn cin;
        struct XringD5500CreateOut cout;
        memset(&cin, 0, sizeof(cin));
        memset(&cout, 0, sizeof(cout));
        cin.width = 64u;
        cin.height = 64u;
        cin.codec = XRING_D5500_CODEC_H264;
        cin.nalu_length_size = 4u;
        size_t coutSize = sizeof(cout);
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_CREATE_DECODER,
                                       &cin, sizeof(cin), &cout, &coutSize);
        if (kr != KERN_SUCCESS || coutSize != sizeof(cout) ||
            cout.dpb_size < 4u || cout.status != 0u || cout.max_in_flight == 0u ||
            (cout.capabilities & 0x3u) != 0x3u ||
            cout.info_words[XRING_D5500_INFO_CODED_W_MBS] != 4u ||
            cout.info_words[XRING_D5500_INFO_CODED_H_MBS] != 4u ||
            cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC] != 1u ||
            cout.info_words[XRING_D5500_INFO_BIT_DEPTH_LUMA_M8] != 0u ||
            cout.info_words[XRING_D5500_INFO_BIT_DEPTH_CHROMA_M8] != 0u ||
            cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH] != 64u ||
            cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT] != 64u) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel0 H264 CreateDecoder kr=0x%x outSz=%zu dpb=%u st=%u mif=%u caps=0x%x mbs=%ux%u cf=%u bd=%u/%u disp=%ux%u\n",
                    (unsigned)kr, coutSize, cout.dpb_size, cout.status, cout.max_in_flight, cout.capabilities,
                    cout.info_words[XRING_D5500_INFO_CODED_W_MBS], cout.info_words[XRING_D5500_INFO_CODED_H_MBS],
                    cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC],
                    cout.info_words[XRING_D5500_INFO_BIT_DEPTH_LUMA_M8], cout.info_words[XRING_D5500_INFO_BIT_DEPTH_CHROMA_M8],
                    cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH], cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT]);
            fail = 1;
        } else {
            printf("[VT_PROBE] sel0 H264 CreateDecoder PASS: dpb_size=%u max_in_flight=%u caps=0x%x mbs=%ux%u cf=%u disp=%ux%u\n",
                   cout.dpb_size, cout.max_in_flight, cout.capabilities,
                   cout.info_words[XRING_D5500_INFO_CODED_W_MBS], cout.info_words[XRING_D5500_INFO_CODED_H_MBS],
                   cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC],
                   cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH], cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT]);
            struct XringD5500DestroyIn din;
            struct XringD5500DestroyOut dout;
            memset(&din, 0, sizeof(din));
            memset(&dout, 0, sizeof(dout));
            size_t doutSize = sizeof(dout);
            kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_DESTROY_DECODER,
                                           &din, sizeof(din), &dout, &doutSize);
            if (kr != KERN_SUCCESS || doutSize != sizeof(dout) || dout.status != 0u) {
                fprintf(stderr, "[VT_PROBE] FAIL: sel1 H264 DestroyDecoder kr=0x%x st=%u\n",
                        (unsigned)kr, (unsigned)dout.status);
                fail = 1;
            }
        }
    }

    /* Selector 0: CreateDecoder HEVC (0x110 -> 0x48, codec=3) */
    struct XringD5500CreateIn cin;
    struct XringD5500CreateOut cout;
    bool sessionCreated = false;
    memset(&cin, 0, sizeof(cin));
    memset(&cout, 0, sizeof(cout));
    cin.width = 128u;
    cin.height = 96u;
    cin.codec = XRING_D5500_CODEC_HEVC;
    cin.nalu_length_size = 4u;
    size_t coutSize = sizeof(cout);
    kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_CREATE_DECODER,
                                   &cin, sizeof(cin), &cout, &coutSize);
    if (kr != KERN_SUCCESS || coutSize != sizeof(cout) ||
        cout.dpb_size < 4u || cout.status != 0u || cout.max_in_flight == 0u ||
        (cout.capabilities & 0x2u) == 0u ||
        cout.info_words[XRING_D5500_INFO_CODED_W_MBS] != 8u ||
        cout.info_words[XRING_D5500_INFO_CODED_H_MBS] != 6u ||
        cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC] != 1u ||
        cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH] != 128u ||
        cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT] != 96u) {
        fprintf(stderr, "[VT_PROBE] FAIL: sel0 HEVC CreateDecoder kr=0x%x outSz=%zu dpb=%u st=%u mif=%u caps=0x%x mbs=%ux%u cf=%u disp=%ux%u\n",
                (unsigned)kr, coutSize, cout.dpb_size, cout.status, cout.max_in_flight, cout.capabilities,
                cout.info_words[XRING_D5500_INFO_CODED_W_MBS], cout.info_words[XRING_D5500_INFO_CODED_H_MBS],
                cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC],
                cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH], cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT]);
        fail = 1;
    } else {
        sessionCreated = true;
        printf("[VT_PROBE] sel0 HEVC CreateDecoder PASS: dpb_size=%u max_in_flight=%u caps=0x%x mbs=%ux%u cf=%u disp=%ux%u\n",
               cout.dpb_size, cout.max_in_flight, cout.capabilities,
               cout.info_words[XRING_D5500_INFO_CODED_W_MBS], cout.info_words[XRING_D5500_INFO_CODED_H_MBS],
               cout.info_words[XRING_D5500_INFO_CHROMA_FORMAT_IDC],
               cout.info_words[XRING_D5500_INFO_DISPLAY_WIDTH], cout.info_words[XRING_D5500_INFO_DISPLAY_HEIGHT]);
    }

    /* Selector 5: SetCryptSession clear=OK, encrypted=kIOReturnUnsupported */
    if (!fail) {
        struct XringD5500CryptIn cryptIn;
        struct XringD5500StatusOut stOut;
        size_t stSize = sizeof(stOut);

        memset(&cryptIn, 0, sizeof(cryptIn));
        memset(&stOut, 0, sizeof(stOut));
        cryptIn.crypt_type = 0u;
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_SET_CRYPT_SESSION,
                                       &cryptIn, sizeof(cryptIn), &stOut, &stSize);
        if (kr != KERN_SUCCESS || stOut.status != 0u) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel5 clear crypt kr=0x%x st=%u\n", (unsigned)kr, stOut.status);
            fail = 1;
        }

        cryptIn.crypt_type = 1u;
        stSize = sizeof(stOut);
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_SET_CRYPT_SESSION,
                                       &cryptIn, sizeof(cryptIn), &stOut, &stSize);
        if (kr != kIOReturnUnsupported) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel5 encrypted expected kIOReturnUnsupported, got 0x%x\n",
                    (unsigned)kr);
            fail = 1;
        } else {
            printf("[VT_PROBE] sel5 SetCryptSession PASS (clear=0, encrypted=kIOReturnUnsupported)\n");
        }
    }

    /* Selector 6: Reserved -> kIOReturnUnsupported */
    if (!fail) {
        uint32_t dummyIn = 0u;
        uint32_t dummyOut = 0u;
        size_t dummySz = sizeof(dummyOut);
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_RESERVED_6,
                                       &dummyIn, sizeof(dummyIn), &dummyOut, &dummySz);
        if (kr != kIOReturnUnsupported) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel6 expected kIOReturnUnsupported, got 0x%x\n",
                    (unsigned)kr);
            fail = 1;
        } else {
            printf("[VT_PROBE] sel6 Reserved PASS (kIOReturnUnsupported)\n");
        }
    }

    /* Selector 1: DestroyDecoder (0x04 -> 0x84) */
    if (sessionCreated) {
        struct XringD5500DestroyIn din;
        struct XringD5500DestroyOut dout;
        memset(&din, 0, sizeof(din));
        memset(&dout, 0, sizeof(dout));
        size_t doutSize = sizeof(dout);
        kr = IOConnectCallStructMethod(conn, XRING_D5500_SEL_DESTROY_DECODER,
                                       &din, sizeof(din), &dout, &doutSize);
        if (kr != KERN_SUCCESS || doutSize != sizeof(dout) || dout.status != 0u) {
            fprintf(stderr, "[VT_PROBE] FAIL: sel1 DestroyDecoder kr=0x%x outSz=%zu st=%u\n",
                    (unsigned)kr, doutSize, (unsigned)dout.status);
            fail = 1;
        } else {
            printf("[VT_PROBE] sel1 DestroyDecoder PASS (released_count=%u)\n",
                   (unsigned)dout.released_count);
        }
    }

    IOServiceClose(conn);
    printf("[VT_PROBE] ABI Smoke Result: %s\n", fail == 0 ? "PASS" : "FAIL");
    return fail;
}

/* ============================================================================
 * 3. Annex-B Splitter & VideoToolbox Multi-Frame Hardware Decode (--vt)
 * ============================================================================ */

struct ProbeClipSpec {
    const char     *name;
    bool            is_hevc;
    bool            is_10bit;
    uint32_t        width;
    uint32_t        height;
    uint32_t        nframes;
    const uint8_t  *annexb;
    size_t          annexb_len;
    const uint32_t *exp_y_crc32;
    const uint32_t *exp_uv_crc32;
    const uint32_t *exp_full_crc32;
    const uint32_t *disp_idx; /* NULL => display order == decode order (0..nframes-1) */
    const int32_t  *norm_dts; /* NULL => DTS == PTS */
};

static const struct ProbeClipSpec kProbeClips[13] = {
    /* H.264 (4 I+P baseline/regression clips) */
    {
        "baseline_64x64_ipp", false, false,
        XRING_TV_BASELINE_64X64_IPP_W, XRING_TV_BASELINE_64X64_IPP_H, XRING_TV_BASELINE_64X64_IPP_NFRAMES,
        kXringTv_baseline_64x64_ipp_annexb, XRING_TV_BASELINE_64X64_IPP_LEN,
        kXringTv_baseline_64x64_ipp_y_crc32, kXringTv_baseline_64x64_ipp_uv_crc32,
        kXringTv_baseline_64x64_ipp_nv12_crc32, NULL, NULL,
    },
    {
        "main_128x96_cabac_ipp", false, false,
        XRING_TV_MAIN_128X96_CABAC_IPP_W, XRING_TV_MAIN_128X96_CABAC_IPP_H, XRING_TV_MAIN_128X96_CABAC_IPP_NFRAMES,
        kXringTv_main_128x96_cabac_ipp_annexb, XRING_TV_MAIN_128X96_CABAC_IPP_LEN,
        kXringTv_main_128x96_cabac_ipp_y_crc32, kXringTv_main_128x96_cabac_ipp_uv_crc32,
        kXringTv_main_128x96_cabac_ipp_nv12_crc32, NULL, NULL,
    },
    {
        "high_128x96_8x8_ipp", false, false,
        XRING_TV_HIGH_128X96_8X8_IPP_W, XRING_TV_HIGH_128X96_8X8_IPP_H, XRING_TV_HIGH_128X96_8X8_IPP_NFRAMES,
        kXringTv_high_128x96_8x8_ipp_annexb, XRING_TV_HIGH_128X96_8X8_IPP_LEN,
        kXringTv_high_128x96_8x8_ipp_y_crc32, kXringTv_high_128x96_8x8_ipp_uv_crc32,
        kXringTv_high_128x96_8x8_ipp_nv12_crc32, NULL, NULL,
    },
    {
        "high_192x108_crop_ipp", false, false,
        XRING_TV_HIGH_192X108_CROP_IPP_W, XRING_TV_HIGH_192X108_CROP_IPP_H, XRING_TV_HIGH_192X108_CROP_IPP_NFRAMES,
        kXringTv_high_192x108_crop_ipp_annexb, XRING_TV_HIGH_192X108_CROP_IPP_LEN,
        kXringTv_high_192x108_crop_ipp_y_crc32, kXringTv_high_192x108_crop_ipp_uv_crc32,
        kXringTv_high_192x108_crop_ipp_nv12_crc32, NULL, NULL,
    },
    /* HEVC Main 8-bit NV12 & Main10 10-bit P010LE (5 I+P baseline/regression clips) */
    {
        "hevc8_64x64_idr", true, false,
        XRING_HEVC_S2B_WIDTH, XRING_HEVC_S2B_HEIGHT, 1u,
        kXringHevc8IdrAnnexB, XRING_HEVC8_IDR_ANNEXB_LEN,
        kXringHevc8IdrYCrc32, kXringHevc8IdrUvCrc32, kXringHevc8IdrFullCrc32, NULL, NULL,
    },
    {
        "hevc10_64x64_idr", true, true,
        XRING_HEVC_S2B_WIDTH, XRING_HEVC_S2B_HEIGHT, 1u,
        kXringHevc10IdrAnnexB, XRING_HEVC10_IDR_ANNEXB_LEN,
        kXringHevc10IdrYCrc32, kXringHevc10IdrUvCrc32, kXringHevc10IdrFullCrc32, NULL, NULL,
    },
    {
        "hevc_main_128x96_ipp", true, false,
        XRING_HTV_HEVC_MAIN_128X96_IPP_W, XRING_HTV_HEVC_MAIN_128X96_IPP_H, XRING_HTV_HEVC_MAIN_128X96_IPP_NFRAMES,
        kXringHtv_hevc_main_128x96_ipp_annexb, XRING_HTV_HEVC_MAIN_128X96_IPP_LEN,
        kXringHtv_hevc_main_128x96_ipp_y_crc32, kXringHtv_hevc_main_128x96_ipp_uv_crc32,
        kXringHtv_hevc_main_128x96_ipp_full_crc32, NULL, NULL,
    },
    {
        "hevc_main10_128x96_ipp", true, true,
        XRING_HTV_HEVC_MAIN10_128X96_IPP_W, XRING_HTV_HEVC_MAIN10_128X96_IPP_H, XRING_HTV_HEVC_MAIN10_128X96_IPP_NFRAMES,
        kXringHtv_hevc_main10_128x96_ipp_annexb, XRING_HTV_HEVC_MAIN10_128X96_IPP_LEN,
        kXringHtv_hevc_main10_128x96_ipp_y_crc32, kXringHtv_hevc_main10_128x96_ipp_uv_crc32,
        kXringHtv_hevc_main10_128x96_ipp_full_crc32, NULL, NULL,
    },
    {
        "hevc_main_192x108_crop_ipp", true, false,
        XRING_HTV_HEVC_MAIN_192X108_CROP_IPP_W, XRING_HTV_HEVC_MAIN_192X108_CROP_IPP_H, XRING_HTV_HEVC_MAIN_192X108_CROP_IPP_NFRAMES,
        kXringHtv_hevc_main_192x108_crop_ipp_annexb, XRING_HTV_HEVC_MAIN_192X108_CROP_IPP_LEN,
        kXringHtv_hevc_main_192x108_crop_ipp_y_crc32, kXringHtv_hevc_main_192x108_crop_ipp_uv_crc32,
        kXringHtv_hevc_main_192x108_crop_ipp_full_crc32, NULL, NULL,
    },
    /* wave3.0 (vcodec@2.6) H.264 & HEVC 9-frame B-pyramid clips (I P B_ref B B P B_ref B B) */
    {
        "h264_main_128x96_ibbp", false, false,
        XRING_TV_H264_MAIN_128X96_IBBP_W, XRING_TV_H264_MAIN_128X96_IBBP_H, XRING_TV_H264_MAIN_128X96_IBBP_NFRAMES,
        kXringTv_h264_main_128x96_ibbp_annexb, XRING_TV_H264_MAIN_128X96_IBBP_LEN,
        kXringTv_h264_main_128x96_ibbp_y_crc32, kXringTv_h264_main_128x96_ibbp_uv_crc32,
        kXringTv_h264_main_128x96_ibbp_nv12_crc32,
        kXringTv_h264_main_128x96_ibbp_disp_idx, kXringTv_h264_main_128x96_ibbp_dts,
    },
    {
        "h264_high_192x108_crop_ibbp", false, false,
        XRING_TV_H264_HIGH_192X108_CROP_IBBP_W, XRING_TV_H264_HIGH_192X108_CROP_IBBP_H, XRING_TV_H264_HIGH_192X108_CROP_IBBP_NFRAMES,
        kXringTv_h264_high_192x108_crop_ibbp_annexb, XRING_TV_H264_HIGH_192X108_CROP_IBBP_LEN,
        kXringTv_h264_high_192x108_crop_ibbp_y_crc32, kXringTv_h264_high_192x108_crop_ibbp_uv_crc32,
        kXringTv_h264_high_192x108_crop_ibbp_nv12_crc32,
        kXringTv_h264_high_192x108_crop_ibbp_disp_idx, kXringTv_h264_high_192x108_crop_ibbp_dts,
    },
    {
        "hevc_main_128x96_ibbp", true, false,
        XRING_HTV_HEVC_MAIN_128X96_IBBP_W, XRING_HTV_HEVC_MAIN_128X96_IBBP_H, XRING_HTV_HEVC_MAIN_128X96_IBBP_NFRAMES,
        kXringHtv_hevc_main_128x96_ibbp_annexb, XRING_HTV_HEVC_MAIN_128X96_IBBP_LEN,
        kXringHtv_hevc_main_128x96_ibbp_y_crc32, kXringHtv_hevc_main_128x96_ibbp_uv_crc32,
        kXringHtv_hevc_main_128x96_ibbp_full_crc32,
        kXringHtv_hevc_main_128x96_ibbp_disp_idx, kXringHtv_hevc_main_128x96_ibbp_dts,
    },
    {
        "hevc_main10_128x96_ibbp", true, true,
        XRING_HTV_HEVC_MAIN10_128X96_IBBP_W, XRING_HTV_HEVC_MAIN10_128X96_IBBP_H, XRING_HTV_HEVC_MAIN10_128X96_IBBP_NFRAMES,
        kXringHtv_hevc_main10_128x96_ibbp_annexb, XRING_HTV_HEVC_MAIN10_128X96_IBBP_LEN,
        kXringHtv_hevc_main10_128x96_ibbp_y_crc32, kXringHtv_hevc_main10_128x96_ibbp_uv_crc32,
        kXringHtv_hevc_main10_128x96_ibbp_full_crc32,
        kXringHtv_hevc_main10_128x96_ibbp_disp_idx, kXringHtv_hevc_main10_128x96_ibbp_dts,
    },
};

struct NalSpan {
    const uint8_t *ptr;
    size_t         len;
    uint8_t        nal_type;
};

static size_t split_annexb_nals(const uint8_t *buf, size_t len, bool is_hevc,
                                struct NalSpan *out, size_t max_out)
{
    size_t count = 0u;
    size_t i = 0u;
    while (i + 3u < len && count < max_out) {
        size_t sc_len = 0u;
        if (buf[i] == 0u && buf[i + 1u] == 0u && buf[i + 2u] == 1u) {
            sc_len = 3u;
        } else if (i + 4u <= len && buf[i] == 0u && buf[i + 1u] == 0u &&
                   buf[i + 2u] == 0u && buf[i + 3u] == 1u) {
            sc_len = 4u;
        } else {
            ++i;
            continue;
        }
        size_t nal_start = i + sc_len;
        size_t j = nal_start;
        while (j + 2u < len) {
            if (buf[j] == 0u && buf[j + 1u] == 0u &&
                (buf[j + 2u] == 1u || (j + 3u < len && buf[j + 2u] == 0u && buf[j + 3u] == 1u))) {
                break;
            }
            ++j;
        }
        if (j + 2u >= len) {
            j = len;
        }
        if (j > nal_start) {
            out[count].ptr = buf + nal_start;
            out[count].len = j - nal_start;
            out[count].nal_type = is_hevc
                                      ? (uint8_t)((buf[nal_start] >> 1) & 0x3Fu)
                                      : (uint8_t)(buf[nal_start] & 0x1Fu);
            ++count;
        }
        i = j;
    }
    return count;
}

struct VtDecodeCtx {
    const struct ProbeClipSpec *clip;
    uint32_t                    frames_received;
    uint32_t                    frames_passed;
    uint32_t                    frames_failed;
    uint32_t                    seen_mask;
    uint32_t                    emit_order[16];
};

static void vt_output_callback(void *decompressionOutputRefCon,
                               void *sourceFrameRefCon,
                               OSStatus status,
                               VTDecodeInfoFlags infoFlags,
                               CVImageBufferRef imageBuffer,
                               CMTime presentationTimeStamp,
                               CMTime presentationDuration)
{
    (void)infoFlags;
    (void)presentationDuration;

    struct VtDecodeCtx *ctx = (struct VtDecodeCtx *)decompressionOutputRefCon;
    uint32_t fidx = (uint32_t)(uintptr_t)sourceFrameRefCon;
    ctx->frames_received++;

    if (status != noErr || !imageBuffer) {
        fprintf(stderr, "[VT_PROBE] clip=%s disp=%u FAIL: VT status=%d infoFlags=0x%x img=%p\n",
                ctx->clip->name, fidx, (int)status, (unsigned)infoFlags, (void *)imageBuffer);
        fflush(stderr);
        ctx->frames_failed++;
        return;
    }

    if (fidx >= ctx->clip->nframes || fidx >= 16u) {
        fprintf(stderr, "[VT_PROBE] clip=%s disp=%u FAIL: out-of-range disp index (nframes=%u)\n",
                ctx->clip->name, fidx, ctx->clip->nframes);
        fflush(stderr);
        ctx->frames_failed++;
        return;
    }

    bool ptsOk = (presentationTimeStamp.timescale > 0 &&
                  presentationTimeStamp.value == (int64_t)fidx);
    bool uniqOk = ((ctx->seen_mask & (1u << fidx)) == 0u);
    ctx->seen_mask |= (1u << fidx);
    if (ctx->frames_received <= 16u) {
        ctx->emit_order[ctx->frames_received - 1u] = fidx;
    }

    CVReturn lrc = CVPixelBufferLockBaseAddress(imageBuffer, kCVPixelBufferLock_ReadOnly);
    if (lrc != kCVReturnSuccess) {
        fprintf(stderr, "[VT_PROBE] clip=%s frame=%u FAIL: CVPixelBufferLockBaseAddress=%d\n",
                ctx->clip->name, fidx, (int)lrc);
        fflush(stderr);
        ctx->frames_failed++;
        return;
    }

    size_t w = CVPixelBufferGetWidth(imageBuffer);
    size_t h = CVPixelBufferGetHeight(imageBuffer);
    OSType fmt = CVPixelBufferGetPixelFormatType(imageBuffer);
    char fmtStr[5];
    fourcc_to_str(fmt, fmtStr);

    bool fmtOk = ctx->clip->is_10bit
                     ? (fmt == kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange ||
                        fmt == kCVPixelFormatType_420YpCbCr10BiPlanarFullRange)
                     : (fmt == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange ||
                        fmt == kCVPixelFormatType_420YpCbCr8BiPlanarFullRange);

    size_t planeCount = CVPixelBufferGetPlaneCount(imageBuffer);
    const uint8_t *yBase = (const uint8_t *)CVPixelBufferGetBaseAddressOfPlane(imageBuffer, 0);
    const uint8_t *uvBase = (const uint8_t *)CVPixelBufferGetBaseAddressOfPlane(imageBuffer, 1);
    size_t yStride = CVPixelBufferGetBytesPerRowOfPlane(imageBuffer, 0);
    size_t uvStride = CVPixelBufferGetBytesPerRowOfPlane(imageBuffer, 1);

    size_t rowBytes = ctx->clip->is_10bit ? (w * 2u) : w;
    if (!fmtOk || w != ctx->clip->width || h != ctx->clip->height || planeCount < 2u ||
        !yBase || !uvBase || yStride < rowBytes || uvStride < rowBytes) {
        fprintf(stderr, "[VT_PROBE] clip=%s frame=%u FAIL: geom=%zux%zu(exp %ux%u) planes=%zu strides=%zu/%zu(min %zu) fmt=%s(ok=%d)\n",
                ctx->clip->name, fidx, w, h, ctx->clip->width, ctx->clip->height,
                planeCount, yStride, uvStride, rowBytes, fmtStr, fmtOk ? 1 : 0);
        fflush(stderr);
        CVPixelBufferUnlockBaseAddress(imageBuffer, kCVPixelBufferLock_ReadOnly);
        ctx->frames_failed++;
        return;
    }

    uint32_t headY = (rowBytes >= 4u) ? rd_le32(yBase) : 0u;
    uint32_t headUv = (rowBytes >= 4u) ? rd_le32(uvBase) : 0u;
    bool saneY = buffer_has_nonzero_nonpoison(yBase, yStride, rowBytes, h);
    bool saneUv = buffer_has_nonzero_nonpoison(uvBase, uvStride, rowBytes, h / 2u);

    uint32_t crcY = 0u;
    uint32_t crcUv = 0u;
    uint32_t crcFull = 0u;
    for (size_t row = 0u; row < h; ++row) {
        const uint8_t *rptr = yBase + row * yStride;
        crcY = crc32_update(crcY, rptr, rowBytes);
        crcFull = crc32_update(crcFull, rptr, rowBytes);
    }
    for (size_t row = 0u; row < (h / 2u); ++row) {
        const uint8_t *rptr = uvBase + row * uvStride;
        crcUv = crc32_update(crcUv, rptr, rowBytes);
        crcFull = crc32_update(crcFull, rptr, rowBytes);
    }

    CVPixelBufferUnlockBaseAddress(imageBuffer, kCVPixelBufferLock_ReadOnly);

    bool ok = saneY && saneUv && ptsOk && uniqOk &&
              (fidx < ctx->clip->nframes) &&
              (crcY == ctx->clip->exp_y_crc32[fidx]) &&
              (crcUv == ctx->clip->exp_uv_crc32[fidx]) &&
              (crcFull == ctx->clip->exp_full_crc32[fidx]);

    printf("[VT_PROBE] clip=%s disp=%u pts=%lld/%d uniq=%d %zux%zu fmt=%s sane=%d/%d head=0x%08x/0x%08x y=0x%08x(exp=0x%08x) uv=0x%08x(exp=0x%08x) full=0x%08x(exp=0x%08x) -> %s\n",
           ctx->clip->name, fidx,
           (long long)presentationTimeStamp.value, (int)presentationTimeStamp.timescale,
           uniqOk ? 1 : 0, w, h, fmtStr, saneY ? 1 : 0, saneUv ? 1 : 0, headY, headUv,
           crcY, (fidx < ctx->clip->nframes) ? ctx->clip->exp_y_crc32[fidx] : 0u,
           crcUv, (fidx < ctx->clip->nframes) ? ctx->clip->exp_uv_crc32[fidx] : 0u,
           crcFull, (fidx < ctx->clip->nframes) ? ctx->clip->exp_full_crc32[fidx] : 0u,
           ok ? "PASS" : "FAIL");
    fflush(stdout);

    if (ok) {
        ctx->frames_passed++;
    } else {
        ctx->frames_failed++;
    }
}

static int run_vt_clip(const struct ProbeClipSpec *clip, bool require_hw)
{
    struct NalSpan nals[64];
    size_t nCount = split_annexb_nals(clip->annexb, clip->annexb_len, clip->is_hevc, nals, 64u);

    const uint8_t *vpsPtr = NULL;
    size_t vpsLen = 0u;
    const uint8_t *spsPtr = NULL;
    size_t spsLen = 0u;
    const uint8_t *ppsPtr = NULL;
    size_t ppsLen = 0u;
    struct NalSpan vclNals[16];
    size_t vclCount = 0u;

    for (size_t i = 0u; i < nCount; ++i) {
        if (clip->is_hevc) {
            if (nals[i].nal_type == 32u && !vpsPtr) {
                vpsPtr = nals[i].ptr;
                vpsLen = nals[i].len;
            } else if (nals[i].nal_type == 33u && !spsPtr) {
                spsPtr = nals[i].ptr;
                spsLen = nals[i].len;
            } else if (nals[i].nal_type == 34u && !ppsPtr) {
                ppsPtr = nals[i].ptr;
                ppsLen = nals[i].len;
            } else if (nals[i].nal_type < 32u && vclCount < 16u) {
                vclNals[vclCount++] = nals[i];
            }
        } else {
            if (nals[i].nal_type == 7u && !spsPtr) {
                spsPtr = nals[i].ptr;
                spsLen = nals[i].len;
            } else if (nals[i].nal_type == 8u && !ppsPtr) {
                ppsPtr = nals[i].ptr;
                ppsLen = nals[i].len;
            } else if ((nals[i].nal_type == 5u || nals[i].nal_type == 1u) && vclCount < 16u) {
                vclNals[vclCount++] = nals[i];
            }
        }
    }

    if ((clip->is_hevc && !vpsPtr) || !spsPtr || !ppsPtr || vclCount != clip->nframes) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: NAL parse vps=%zu sps=%zu pps=%zu vcl=%zu(exp %u)\n",
                clip->name, vpsLen, spsLen, ppsLen, vclCount, clip->nframes);
        return 1;
    }

    CMVideoFormatDescriptionRef fmtDesc = NULL;
    OSStatus os = noErr;
    if (clip->is_hevc) {
        const uint8_t *paramPtrs[3] = { vpsPtr, spsPtr, ppsPtr };
        const size_t paramLens[3] = { vpsLen, spsLen, ppsLen };
        os = CMVideoFormatDescriptionCreateFromHEVCParameterSets(
            kCFAllocatorDefault, 3, paramPtrs, paramLens, 4, NULL, &fmtDesc);
    } else {
        const uint8_t *paramPtrs[2] = { spsPtr, ppsPtr };
        const size_t paramLens[2] = { spsLen, ppsLen };
        os = CMVideoFormatDescriptionCreateFromH264ParameterSets(
            kCFAllocatorDefault, 2, paramPtrs, paramLens, 4, &fmtDesc);
    }
    if (os != noErr || !fmtDesc) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: CMVideoFormatDescriptionCreate(%s)=%d\n",
                clip->name, clip->is_hevc ? "HEVC" : "H264", (int)os);
        return 1;
    }

    CFMutableDictionaryRef decSpec = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    if (require_hw) {
        CFDictionarySetValue(decSpec,
                             kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder,
                             kCFBooleanTrue);
    } else {
        CFDictionarySetValue(decSpec,
                             kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder,
                             kCFBooleanTrue);
    }

    CFMutableDictionaryRef dstAttrs = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 4, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    int32_t pixFmt = clip->is_10bit
                         ? (int32_t)kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange
                         : (int32_t)kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    CFNumberRef pixFmtNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &pixFmt);
    CFDictionaryRef emptySurf = CFDictionaryCreate(
        kCFAllocatorDefault, NULL, NULL, 0,
        &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferPixelFormatTypeKey, pixFmtNum);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferIOSurfacePropertiesKey, emptySurf);
    CFRelease(pixFmtNum);
    CFRelease(emptySurf);

    struct VtDecodeCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.clip = clip;

    VTDecompressionOutputCallbackRecord cbRec;
    cbRec.decompressionOutputCallback = vt_output_callback;
    cbRec.decompressionOutputRefCon = &ctx;

    VTDecompressionSessionRef sess = NULL;
    os = VTDecompressionSessionCreate(kCFAllocatorDefault, fmtDesc, decSpec, dstAttrs, &cbRec, &sess);
    CFRelease(decSpec);
    CFRelease(dstAttrs);
    if (os != noErr || !sess) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: VTDecompressionSessionCreate(require_hw=%d)=%d\n",
                clip->name, require_hw ? 1 : 0, (int)os);
        CFRelease(fmtDesc);
        return 1;
    }

    /* Query whether VideoToolbox actually selected the hardware decoder.
     * On iPadOS 27, macOS-only kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder
     * returns kVTPropertyNotSupportedErr (-12900); do NOT abort in that case since
     * VTIsHardwareDecodeSupported + RequireHardwareAcceleratedVideoDecoder already passed. */
    CFBooleanRef usingHw = NULL;
    OSStatus propOs = VTSessionCopyProperty(
        sess, kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder,
        kCFAllocatorDefault, &usingHw);
    bool isUsingHw = (propOs == noErr && usingHw == kCFBooleanTrue);
    bool explicitSw = (propOs == noErr && usingHw != kCFBooleanTrue);
    const char *hwTag = (propOs == noErr)
                            ? (isUsingHw ? "1" : "0")
                            : ((propOs == kVTPropertyNotSupportedErr) ? "n/a(iPadOS27)" : "n/a");
    if (usingHw) CFRelease(usingHw);
    printf("[VT_PROBE] clip=%s session created: require_hw=%d using_hw=%s propOs=%d frames=%u\n",
           clip->name, require_hw ? 1 : 0, hwTag, (int)propOs, clip->nframes);
    fflush(stdout);

    int fail = 0;
    if (require_hw && explicitSw) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: HW decoder required but UsingHardwareAcceleratedVideoDecoder=false\n",
                clip->name);
        fflush(stderr);
        fail = 1;
    }

    for (uint32_t f = 0u; f < clip->nframes && !fail && ctx.frames_failed == 0u; ++f) {
        size_t nalLen = vclNals[f].len;
        size_t avccLen = 4u + nalLen;
        uint8_t *avccBuf = (uint8_t *)malloc(avccLen);
        if (!avccBuf) {
            fail = 1;
            break;
        }
        avccBuf[0] = (uint8_t)((nalLen >> 24) & 0xFFu);
        avccBuf[1] = (uint8_t)((nalLen >> 16) & 0xFFu);
        avccBuf[2] = (uint8_t)((nalLen >> 8) & 0xFFu);
        avccBuf[3] = (uint8_t)(nalLen & 0xFFu);
        memcpy(avccBuf + 4u, vclNals[f].ptr, nalLen);

        CMBlockBufferRef blockBuf = NULL;
        os = CMBlockBufferCreateWithMemoryBlock(
            kCFAllocatorDefault, avccBuf, avccLen, kCFAllocatorMalloc,
            NULL, 0, avccLen, 0, &blockBuf);
        if (os != noErr || !blockBuf) {
            free(avccBuf);
            fprintf(stderr, "[VT_PROBE] clip=%s frame=%u FAIL: CMBlockBufferCreate=%d\n",
                    clip->name, f, (int)os);
            fail = 1;
            break;
        }

        uint32_t disp = clip->disp_idx ? clip->disp_idx[f] : f;
        int32_t dts = clip->norm_dts ? clip->norm_dts[f] : (int32_t)f;
        CMSampleTimingInfo timing;
        timing.duration = CMTimeMake(1, 30);
        timing.presentationTimeStamp = CMTimeMake((int64_t)disp, 30);
        timing.decodeTimeStamp = CMTimeMake((int64_t)dts, 30);

        CMSampleBufferRef sampleBuf = NULL;
        os = CMSampleBufferCreateReady(
            kCFAllocatorDefault, blockBuf, fmtDesc, 1, 1, &timing, 1, &avccLen, &sampleBuf);
        CFRelease(blockBuf);
        if (os != noErr || !sampleBuf) {
            fprintf(stderr, "[VT_PROBE] clip=%s frame=%u FAIL: CMSampleBufferCreateReady=%d\n",
                    clip->name, f, (int)os);
            fail = 1;
            break;
        }

        VTDecodeInfoFlags outFlags = 0;
        os = VTDecompressionSessionDecodeFrame(
            sess, sampleBuf, 0, (void *)(uintptr_t)disp, &outFlags);
        CFRelease(sampleBuf);
        if (os != noErr) {
            fprintf(stderr, "[VT_PROBE] clip=%s frame=%u FAIL: VTDecodeFrame=%d flags=0x%x\n",
                    clip->name, f, (int)os, (unsigned)outFlags);
            fail = 1;
            break;
        }
    }

    if (!fail && ctx.frames_failed == 0u) {
        (void)VTDecompressionSessionFinishDelayedFrames(sess);
        (void)VTDecompressionSessionWaitForAsynchronousFrames(sess);
    }
    VTDecompressionSessionInvalidate(sess);
    CFRelease(sess);
    CFRelease(fmtDesc);

    uint32_t expMask = (clip->nframes < 32u) ? ((1u << clip->nframes) - 1u) : 0xFFFFFFFFu;
    if (clip->disp_idx != NULL) {
        printf("[VT_PROBE] clip=%s emit_order=[", clip->name);
        for (uint32_t k = 0u; k < ctx.frames_received && k < 16u; ++k) {
            printf("%s%u", (k > 0u) ? "," : "", ctx.emit_order[k]);
        }
        printf("] seen_mask=0x%x(exp=0x%x)\n", ctx.seen_mask, expMask);
        fflush(stdout);
    }

    if (ctx.frames_received != clip->nframes ||
        ctx.frames_passed != clip->nframes ||
        ctx.frames_failed != 0u ||
        ctx.seen_mask != expMask) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: recv=%u pass=%u fail=%u exp=%u seen=0x%x(exp=0x%x)\n",
                clip->name, ctx.frames_received, ctx.frames_passed, ctx.frames_failed,
                clip->nframes, ctx.seen_mask, expMask);
        fflush(stderr);
        fail = 1;
    }
    return fail;
}

static int check_iosurface_cvpixelbuffer_access(void)
{
    CFMutableDictionaryRef attrs = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionaryRef emptySurf = CFDictionaryCreate(
        kCFAllocatorDefault, NULL, NULL, 0,
        &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(attrs, kCVPixelBufferIOSurfacePropertiesKey, emptySurf);
    CVPixelBufferRef pb = NULL;
    CVReturn cvr = CVPixelBufferCreate(
        kCFAllocatorDefault, 64, 64,
        kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, attrs, &pb);
    CFRelease(emptySurf);
    CFRelease(attrs);
    if (cvr != kCVReturnSuccess || !pb) {
        fprintf(stderr, "[VT_PROBE] FAIL: IOSurface CVPixelBuffer pre-check failed (cvr=%d; check IOSurfaceRootUserClient entitlement)\n",
                (int)cvr);
        fflush(stderr);
        return 1;
    }
    CVPixelBufferRelease(pb);
    printf("[VT_PROBE] IOSurface CVPixelBuffer pre-check: PASS (IOSurfaceRootUserClient MACF OK)\n");
    fflush(stdout);
    return 0;
}

static int run_vt_corrupt_recover_test(bool require_hw)
{
    printf("[VT_PROBE] === Error-Recovery Silicon Test (Corrupt CABAC -> Clean 3-Clip Decode) ===\n");
    fflush(stdout);

    /* 1. Build a corrupt CABAC IDR frame from main_128x96_cabac_ipp:
     *    preserve SPS/PPS and IDR slice header bytes, corrupt CABAC payload tail so
     *    AppleD5500 submits a real VCMD job and VC9000D triggers DEC_ERROR_INT. */
    const struct ProbeClipSpec *cabac = &kProbeClips[1];
    struct NalSpan nals[64];
    size_t nCount = split_annexb_nals(cabac->annexb, cabac->annexb_len, false, nals, 64u);
    const uint8_t *spsPtr = NULL, *ppsPtr = NULL, *idrPtr = NULL;
    size_t spsLen = 0u, ppsLen = 0u, idrLen = 0u;
    for (size_t i = 0u; i < nCount; ++i) {
        if (nals[i].nal_type == 7u && !spsPtr) { spsPtr = nals[i].ptr; spsLen = nals[i].len; }
        else if (nals[i].nal_type == 8u && !ppsPtr) { ppsPtr = nals[i].ptr; ppsLen = nals[i].len; }
        else if (nals[i].nal_type == 5u && !idrPtr) { idrPtr = nals[i].ptr; idrLen = nals[i].len; }
    }
    if (!spsPtr || !ppsPtr || !idrPtr || idrLen < 24u) {
        fprintf(stderr, "[VT_PROBE] error-recover FAIL: missing CABAC IDR NALs\n");
        return 1;
    }

    const uint8_t *paramPtrs[2] = { spsPtr, ppsPtr };
    const size_t paramLens[2] = { spsLen, ppsLen };
    CMVideoFormatDescriptionRef fmtDesc = NULL;
    OSStatus os = CMVideoFormatDescriptionCreateFromH264ParameterSets(
        kCFAllocatorDefault, 2, paramPtrs, paramLens, 4, &fmtDesc);
    if (os != noErr || !fmtDesc) {
        fprintf(stderr, "[VT_PROBE] error-recover FAIL: fmtDesc=%d\n", (int)os);
        return 1;
    }

    CFMutableDictionaryRef decSpec = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(decSpec,
                         require_hw ? kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder
                                    : kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder,
                         kCFBooleanTrue);
    CFMutableDictionaryRef dstAttrs = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 4, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    int32_t pixFmt = (int32_t)kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    CFNumberRef pixFmtNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &pixFmt);
    CFDictionaryRef emptySurf = CFDictionaryCreate(
        kCFAllocatorDefault, NULL, NULL, 0,
        &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferPixelFormatTypeKey, pixFmtNum);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferIOSurfacePropertiesKey, emptySurf);
    CFRelease(pixFmtNum);
    CFRelease(emptySurf);

    struct VtDecodeCtx dummyCtx;
    memset(&dummyCtx, 0, sizeof(dummyCtx));
    dummyCtx.clip = cabac;
    VTDecompressionOutputCallbackRecord cbRec;
    cbRec.decompressionOutputCallback = vt_output_callback;
    cbRec.decompressionOutputRefCon = &dummyCtx;

    VTDecompressionSessionRef sess = NULL;
    os = VTDecompressionSessionCreate(kCFAllocatorDefault, fmtDesc, decSpec, dstAttrs, &cbRec, &sess);
    CFRelease(decSpec);
    CFRelease(dstAttrs);
    if (os != noErr || !sess) {
        fprintf(stderr, "[VT_PROBE] error-recover FAIL: sessionCreate=%d\n", (int)os);
        CFRelease(fmtDesc);
        return 1;
    }

    size_t avccLen = 4u + idrLen;
    uint8_t *badBuf = (uint8_t *)malloc(avccLen);
    if (badBuf) {
        badBuf[0] = (uint8_t)((idrLen >> 24) & 0xFFu);
        badBuf[1] = (uint8_t)((idrLen >> 16) & 0xFFu);
        badBuf[2] = (uint8_t)((idrLen >> 8) & 0xFFu);
        badBuf[3] = (uint8_t)(idrLen & 0xFFu);
        memcpy(badBuf + 4u, idrPtr, idrLen);
        /* Keep first 8 bytes (NAL hdr + slice header), corrupt CABAC body with 0xFF/0xAA */
        for (size_t k = 8u; k < idrLen; ++k) {
            badBuf[4u + k] ^= (uint8_t)((k & 1u) ? 0xFFu : 0xAAu);
        }
        CMBlockBufferRef bb = NULL;
        if (CMBlockBufferCreateWithMemoryBlock(kCFAllocatorDefault, badBuf, avccLen,
                                               kCFAllocatorMalloc, NULL, 0, avccLen, 0, &bb) == noErr && bb) {
            CMSampleTimingInfo timing;
            timing.duration = CMTimeMake(1, 30);
            timing.presentationTimeStamp = CMTimeMake(0, 30);
            timing.decodeTimeStamp = timing.presentationTimeStamp;
            CMSampleBufferRef sb = NULL;
            if (CMSampleBufferCreateReady(kCFAllocatorDefault, bb, fmtDesc, 1, 1, &timing, 1, &avccLen, &sb) == noErr && sb) {
                VTDecodeInfoFlags flags = 0;
                OSStatus dos = VTDecompressionSessionDecodeFrame(sess, sb, 0, (void *)0, &flags);
                (void)VTDecompressionSessionFinishDelayedFrames(sess);
                (void)VTDecompressionSessionWaitForAsynchronousFrames(sess);
                printf("[VT_PROBE] error-recover: corrupt CABAC submitted (decodeOs=%d recv=%u fail=%u)\n",
                       (int)dos, dummyCtx.frames_received, dummyCtx.frames_failed);
                CFRelease(sb);
            }
            CFRelease(bb);
        } else {
            free(badBuf);
        }
    }
    VTDecompressionSessionInvalidate(sess);
    CFRelease(sess);
    CFRelease(fmtDesc);

    /* 2. Immediately prove VC9000D/VCMD/Media1 AXI did NOT wedge across H.264 Baseline, CABAC & HEVC */
    const size_t checkIdx[3] = { 0u, 1u, 4u };
    int fail = 0;
    for (size_t k = 0u; k < 3u; ++k) {
        if (run_vt_clip(&kProbeClips[checkIdx[k]], require_hw) != 0) {
            fail = 1;
        }
    }
    printf("[VT_PROBE] Error-Recovery Result: %s\n", fail == 0 ? "PASS" : "FAIL");
    fflush(stdout);
    return fail;
}

static int run_vt_probe(bool require_hw, const char *codec_filter,
                        const char *clip_filter, bool fail_fast)
{
    printf("[VT_PROBE] === VideoToolbox H.264 + HEVC (8b/10b) Hardware Decode Probe ===\n");
    fflush(stdout);
    if (check_iosurface_cvpixelbuffer_access() != 0) {
        return 1;
    }
    Boolean h264Hw = VTIsHardwareDecodeSupported(kCMVideoCodecType_H264);
    Boolean hevcHw = VTIsHardwareDecodeSupported(kCMVideoCodecType_HEVC);
    printf("[VT_PROBE] VTIsHardwareDecodeSupported: H264=%d HEVC=%d\n",
           h264Hw ? 1 : 0, hevcHw ? 1 : 0);
    fflush(stdout);

    int fail = 0;
    if (require_hw && !h264Hw) {
        fprintf(stderr, "[VT_PROBE] FAIL: H264 HW decode not reported (set vcodec.d5500=1)\n");
        fail = 1;
    }
    if (require_hw && !hevcHw) {
        fprintf(stderr, "[VT_PROBE] FAIL: HEVC HW decode not reported (set vcodec.d5500=1)\n");
        fail = 1;
    }

    const size_t nclips = sizeof(kProbeClips) / sizeof(kProbeClips[0]);
    int clip_res[16];
    for (size_t i = 0u; i < nclips; ++i) clip_res[i] = -1;

    size_t ran = 0u;
    size_t passed_clips = 0u;
    for (size_t i = 0u; i < nclips; ++i) {
        if (codec_filter) {
            if (strcmp(codec_filter, "h264") == 0 && kProbeClips[i].is_hevc) continue;
            if (strcmp(codec_filter, "hevc") == 0 && !kProbeClips[i].is_hevc) continue;
        }
        if (clip_filter && strcmp(clip_filter, kProbeClips[i].name) != 0) {
            continue;
        }
        ++ran;
        int crc = run_vt_clip(&kProbeClips[i], require_hw);
        clip_res[i] = crc;
        if (crc == 0) {
            ++passed_clips;
        } else {
            fail = 1;
            if (fail_fast) break;
        }
    }
    if (ran == 0u) {
        fprintf(stderr, "[VT_PROBE] FAIL: no matching clip (codec=%s clip=%s)\n",
                codec_filter ? codec_filter : "*", clip_filter ? clip_filter : "*");
        return 1;
    }

    printf("[VT_PROBE] --- Per-Clip Summary (%zu/%zu PASS) ---\n", passed_clips, ran);
    for (size_t i = 0u; i < nclips; ++i) {
        if (clip_res[i] >= 0) {
            printf("[VT_PROBE]   [%s] %-28s (%s %ux%u %uf)\n",
                   clip_res[i] == 0 ? "PASS" : "FAIL",
                   kProbeClips[i].name,
                   kProbeClips[i].is_hevc ? (kProbeClips[i].is_10bit ? "HEVC10" : "HEVC8 ") : "H264  ",
                   kProbeClips[i].width, kProbeClips[i].height, kProbeClips[i].nframes);
        }
    }
    printf("[VT_PROBE] VideoToolbox Probe Result: %s (%zu/%zu clips)\n",
           fail == 0 ? "PASS" : "FAIL", passed_clips, ran);
    fflush(stdout);
    return fail;
}

static int run_vt_av1_probe(void)
{
    printf("[VT_PROBE] === VideoToolbox AV1 Main 8-bit Decode Probe (AV1SW + Metal) ===\n");
    fflush(stdout);
    if (check_iosurface_cvpixelbuffer_access() != 0) {
        return 1;
    }

    Boolean av1Hw = VTIsHardwareDecodeSupported(XRING_CODEC_AV1);
    printf("[VT_PROBE] VTIsHardwareDecodeSupported: AV1=%d\n", av1Hw ? 1 : 0);
    fflush(stdout);

    CFDataRef av1cData = CFDataCreate(kCFAllocatorDefault,
                                      kXringAv1_64x64_av1c,
                                      (CFIndex)sizeof(kXringAv1_64x64_av1c));
    if (!av1cData) {
        fprintf(stderr, "[VT_PROBE] clip=av1_main_64x64_key FAIL: CFDataCreate(av1C) returned NULL\n");
        return 1;
    }

    CFMutableDictionaryRef atoms = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(atoms, CFSTR("av1C"), av1cData);
    CFRelease(av1cData);

    CFMutableDictionaryRef exts = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(exts, kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms, atoms);
    CFDictionarySetValue(exts, kCMFormatDescriptionExtension_FullRangeVideo, kCFBooleanFalse);
    CFRelease(atoms);

    CMVideoFormatDescriptionRef fmtDesc = NULL;
    OSStatus os = CMVideoFormatDescriptionCreate(
        kCFAllocatorDefault, XRING_CODEC_AV1,
        (int32_t)XRING_AV1_64X64_W, (int32_t)XRING_AV1_64X64_H,
        exts, &fmtDesc);
    CFRelease(exts);
    if (os != noErr || !fmtDesc) {
        fprintf(stderr, "[VT_PROBE] clip=av1_main_64x64_key FAIL: CMVideoFormatDescriptionCreate(AV1)=%d\n",
                (int)os);
        return 1;
    }

    CFMutableDictionaryRef dstAttrs = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 4, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    int32_t pixFmt = (int32_t)kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
    CFNumberRef pixFmtNum = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &pixFmt);
    CFDictionaryRef emptySurf = CFDictionaryCreate(
        kCFAllocatorDefault, NULL, NULL, 0,
        &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferPixelFormatTypeKey, pixFmtNum);
    CFDictionarySetValue(dstAttrs, kCVPixelBufferIOSurfacePropertiesKey, emptySurf);
    CFRelease(pixFmtNum);
    CFRelease(emptySurf);

    static const uint32_t kAv1ExpY[1] = { XRING_AV1_64X64_Y_CRC32 };
    static const uint32_t kAv1ExpUv[1] = { XRING_AV1_64X64_UV_CRC32 };
    static const uint32_t kAv1ExpFull[1] = { XRING_AV1_64X64_NV12_CRC32 };
    static const struct ProbeClipSpec kAv1Clip = {
        "av1_main_64x64_key", false, false,
        XRING_AV1_64X64_W, XRING_AV1_64X64_H, 1u,
        kXringAv1_64x64_sample, sizeof(kXringAv1_64x64_sample),
        kAv1ExpY, kAv1ExpUv, kAv1ExpFull, NULL, NULL,
    };

    struct VtDecodeCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.clip = &kAv1Clip;

    VTDecompressionOutputCallbackRecord cbRec;
    cbRec.decompressionOutputCallback = vt_output_callback;
    cbRec.decompressionOutputRefCon = &ctx;

    /* Pass decSpec=NULL to prove libviolin27_vcodec.dylib unlocks AV1SW + Metal
     * transparently for all apps without manual EnableAppleOnlySWAV1 or HW flag. */
    VTDecompressionSessionRef sess = NULL;
    os = VTDecompressionSessionCreate(kCFAllocatorDefault, fmtDesc, NULL, dstAttrs, &cbRec, &sess);
    CFRelease(dstAttrs);
    if (os != noErr || !sess) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: VTDecompressionSessionCreate(AV1, decSpec=NULL)=%d\n",
                kAv1Clip.name, (int)os);
        CFRelease(fmtDesc);
        return 1;
    }

    printf("[VT_PROBE] clip=%s session created: av1_supported=%d decSpec=NULL sample=%zuB\n",
           kAv1Clip.name, av1Hw ? 1 : 0, sizeof(kXringAv1_64x64_sample));
    fflush(stdout);

    int fail = 0;
    size_t sampleLen = sizeof(kXringAv1_64x64_sample);
    uint8_t *sampleCopy = (uint8_t *)malloc(sampleLen);
    if (!sampleCopy) {
        fail = 1;
    } else {
        memcpy(sampleCopy, kXringAv1_64x64_sample, sampleLen);
        CMBlockBufferRef blockBuf = NULL;
        os = CMBlockBufferCreateWithMemoryBlock(
            kCFAllocatorDefault, sampleCopy, sampleLen, kCFAllocatorMalloc,
            NULL, 0, sampleLen, 0, &blockBuf);
        if (os != noErr || !blockBuf) {
            free(sampleCopy);
            fprintf(stderr, "[VT_PROBE] clip=%s FAIL: CMBlockBufferCreate=%d\n",
                    kAv1Clip.name, (int)os);
            fail = 1;
        } else {
            CMSampleTimingInfo timing;
            timing.duration = CMTimeMake(1, 30);
            timing.presentationTimeStamp = CMTimeMake(0, 30);
            timing.decodeTimeStamp = timing.presentationTimeStamp;

            CMSampleBufferRef sampleBuf = NULL;
            os = CMSampleBufferCreateReady(
                kCFAllocatorDefault, blockBuf, fmtDesc, 1, 1, &timing, 1, &sampleLen, &sampleBuf);
            CFRelease(blockBuf);
            if (os != noErr || !sampleBuf) {
                fprintf(stderr, "[VT_PROBE] clip=%s FAIL: CMSampleBufferCreateReady=%d\n",
                        kAv1Clip.name, (int)os);
                fail = 1;
            } else {
                VTDecodeInfoFlags outFlags = 0;
                os = VTDecompressionSessionDecodeFrame(sess, sampleBuf, 0, (void *)0, &outFlags);
                CFRelease(sampleBuf);
                if (os != noErr) {
                    fprintf(stderr, "[VT_PROBE] clip=%s FAIL: VTDecodeFrame=%d flags=0x%x\n",
                            kAv1Clip.name, (int)os, (unsigned)outFlags);
                    fail = 1;
                }
            }
        }
    }

    if (!fail && ctx.frames_failed == 0u) {
        (void)VTDecompressionSessionFinishDelayedFrames(sess);
        (void)VTDecompressionSessionWaitForAsynchronousFrames(sess);
    }
    VTDecompressionSessionInvalidate(sess);
    CFRelease(sess);
    CFRelease(fmtDesc);

    if (ctx.frames_received != 1u || ctx.frames_passed != 1u ||
        ctx.frames_failed != 0u || ctx.seen_mask != 1u) {
        fprintf(stderr, "[VT_PROBE] clip=%s FAIL: recv=%u pass=%u fail=%u seen=0x%x exp=1\n",
                kAv1Clip.name, ctx.frames_received, ctx.frames_passed, ctx.frames_failed, ctx.seen_mask);
        fflush(stderr);
        fail = 1;
    }
    printf("[VT_PROBE] VideoToolbox AV1 Probe Result: %s (1 frame %ux%u NV12)\n",
           fail == 0 ? "PASS" : "FAIL", XRING_AV1_64X64_W, XRING_AV1_64X64_H);
    fflush(stdout);
    return fail;
}

int main(int argc, char **argv)
{
    setvbuf(stdout, NULL, _IOLBF, 0);
    bool do_abi = false;
    bool do_vt = false;
    bool do_av1 = false;
    bool do_err_recover = false;
    bool require_hw = true;
    bool fail_fast = false;
    const char *codec_filter = NULL;
    const char *clip_filter = NULL;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--abi") == 0) {
            do_abi = true;
        } else if (strcmp(argv[i], "--vt") == 0) {
            do_vt = true;
        } else if (strcmp(argv[i], "--av1") == 0) {
            do_av1 = true;
        } else if (strcmp(argv[i], "--error-recover") == 0) {
            do_err_recover = true;
        } else if (strcmp(argv[i], "--fail-fast") == 0) {
            fail_fast = true;
        } else if (strcmp(argv[i], "--allow-sw") == 0) {
            require_hw = false;
        } else if (strcmp(argv[i], "--codec") == 0 && i + 1 < argc) {
            codec_filter = argv[++i];
        } else if (strcmp(argv[i], "--clip") == 0 && i + 1 < argc) {
            clip_filter = argv[++i];
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            printf("Usage: %s [--abi] [--vt] [--av1] [--error-recover] [--fail-fast] [--allow-sw] [--codec h264|hevc] [--clip NAME]\n", argv[0]);
            return 0;
        } else {
            fprintf(stderr, "Unknown arg: %s\n", argv[i]);
            return 2;
        }
    }
    if (!do_abi && !do_vt && !do_av1 && !do_err_recover) {
        do_abi = true;
        do_vt = true;
        do_av1 = true;
    }

    int rc = 0;
    if (do_abi && run_abi_probe() != 0) rc = 1;
    if (do_vt && run_vt_probe(require_hw, codec_filter, clip_filter, fail_fast) != 0) rc = 1;
    if (do_av1 && run_vt_av1_probe() != 0) rc = 1;
    if (do_err_recover && run_vt_corrupt_recover_test(require_hw) != 0) rc = 1;
    printf("[VT_PROBE] OVERALL: %s\n", rc == 0 ? "PASS" : "FAIL");
    return rc;
}
