/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * violin_mic_test.c — End-to-end CoreAudio AVAudioSession + AudioQueue microphone verifier
 * for Xiaomi Pad 7S Pro (violin / iPadOS 27.0.1 24A446 arm64e).
 *
 * 1. Activates AVAudioSessionCategoryRecord (or PlayAndRecord) via AVFAudio + ObjC runtime.
 * 2. Prints availableInputs / currentRoute / inputAvailable diagnostics.
 * 3. Records 48 kHz mono 16-bit PCM via AudioQueueNewInput -> AudioQueueStart,
 *    exercising audiomxd -> ViolinAudioPlugIn v1.7 -> ViolinAudioService v1.7 ->
 *    CS47L92 + HiFi5 ADSP XR_TDM9_TX, printing real-time callbacks/peak/RMS/dBFS + WAV.
 */
#include <CoreFoundation/CoreFoundation.h>
#include <dlfcn.h>
#include <math.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct {
    double   mSampleRate;
    uint32_t mFormatID;
    uint32_t mFormatFlags;
    uint32_t mBytesPerPacket;
    uint32_t mFramesPerPacket;
    uint32_t mBytesPerFrame;
    uint32_t mChannelsPerFrame;
    uint32_t mBitsPerChannel;
    uint32_t mReserved;
} MyASBD;

typedef struct {
    uint32_t mAudioDataBytesCapacity;
    void    *mAudioData;
    uint32_t mAudioDataByteSize;
    void    *mUserData;
    uint32_t mPacketDescriptionCapacity;
    void    *mPacketDescriptions;
    uint32_t mPacketDescriptionCount;
} MyAQBuffer;

typedef void *MyAudioQueueRef;
typedef MyAQBuffer *MyAQBufferRef;

typedef void (*MyAQInputCallback)(void *inUserData,
                                  MyAudioQueueRef inAQ,
                                  MyAQBufferRef inBuffer,
                                  const void *inStartTime,
                                  uint32_t inNumPacketDescs,
                                  const void *inPacketDescs);

typedef int32_t (*fn_AQNewInput)(const MyASBD *, MyAQInputCallback, void *,
                                 CFRunLoopRef, CFStringRef, uint32_t, MyAudioQueueRef *);
typedef int32_t (*fn_AQAllocBuf)(MyAudioQueueRef, uint32_t, MyAQBufferRef *);
typedef int32_t (*fn_AQEnqueueBuf)(MyAudioQueueRef, MyAQBufferRef, uint32_t, const void *);
typedef int32_t (*fn_AQStart)(MyAudioQueueRef, const void *);
typedef int32_t (*fn_AQStop)(MyAudioQueueRef, uint8_t);
typedef int32_t (*fn_AQDispose)(MyAudioQueueRef, uint8_t);

static fn_AQEnqueueBuf gEnqueueBuf = NULL;

typedef struct {
    FILE *wav;
    atomic_uint_fast64_t total_samples;
    atomic_uint_fast64_t nz_samples;
    atomic_uint_fast64_t sum_sq;
    atomic_uint_fast32_t peak_abs;
    atomic_uint_fast32_t callbacks;
    atomic_int running;
} CaptureState;

static void print_ns_desc(const char *tag, id obj)
{
    if (!obj) {
        printf("[%s] (nil)\n", tag);
        return;
    }
    id desc = ((id (*)(id, SEL))objc_msgSend)(obj, sel_registerName("description"));
    const char *s = desc ? ((const char *(*)(id, SEL))objc_msgSend)(desc, sel_registerName("UTF8String")) : "(null)";
    printf("[%s] %s\n", tag, s ? s : "(null)");
}

static int activate_record_session(int play_and_record)
{
    void *avf = dlopen("/System/Library/Frameworks/AVFAudio.framework/AVFAudio", RTLD_NOW);
    if (!avf) {
        avf = dlopen("/System/Library/Frameworks/AVFoundation.framework/AVFoundation", RTLD_NOW);
    }
    if (!avf) {
        fprintf(stderr, "[SESSION] dlopen AVFAudio failed: %s\n", dlerror());
        return -1;
    }
    Class cls = objc_getClass("AVAudioSession");
    if (!cls) {
        fprintf(stderr, "[SESSION] AVAudioSession class not found\n");
        return -2;
    }
    id sess = ((id (*)(Class, SEL))objc_msgSend)(cls, sel_registerName("sharedInstance"));
    if (!sess) {
        fprintf(stderr, "[SESSION] sharedInstance nil\n");
        return -3;
    }
    CFStringRef cat = play_and_record
        ? CFSTR("AVAudioSessionCategoryPlayAndRecord")
        : CFSTR("AVAudioSessionCategoryRecord");
    id err = NULL;
    BOOL ok1 = ((BOOL (*)(id, SEL, id, id *))objc_msgSend)(
        sess, sel_registerName("setCategory:error:"), (id)cat, &err);
    printf("[SESSION] setCategory(%s) ok=%d\n",
           play_and_record ? "PlayAndRecord" : "Record", (int)ok1);
    if (!ok1 && err) print_ns_desc("SESSION_CAT_ERR", err);

    err = NULL;
    BOOL ok2 = ((BOOL (*)(id, SEL, BOOL, id *))objc_msgSend)(
        sess, sel_registerName("setActive:error:"), (BOOL)1, &err);
    printf("[SESSION] setActive(YES) ok=%d\n", (int)ok2);
    if (!ok2 && err) print_ns_desc("SESSION_ACT_ERR", err);

    BOOL inAvail = ((BOOL (*)(id, SEL))objc_msgSend)(sess, sel_registerName("isInputAvailable"));
    id inputs = ((id (*)(id, SEL))objc_msgSend)(sess, sel_registerName("availableInputs"));
    id route = ((id (*)(id, SEL))objc_msgSend)(sess, sel_registerName("currentRoute"));
    printf("[SESSION] isInputAvailable=%d\n", (int)inAvail);
    print_ns_desc("AVAIL_INPUTS", inputs);
    print_ns_desc("CURRENT_ROUTE", route);
    fflush(stdout);
    return (ok1 && ok2) ? 0 : -4;
}

static void write_wav_header(FILE *f, uint32_t data_bytes, uint32_t rate)
{
    uint8_t h[44];
    uint32_t riff_sz = 36u + data_bytes;
    uint32_t fmt_sz = 16u;
    uint16_t pcm = 1u, ch = 1u, bits = 16u;
    uint32_t byte_rate = rate * 2u;
    uint16_t align = 2u;
    memcpy(h + 0, "RIFF", 4);
    memcpy(h + 4, &riff_sz, 4);
    memcpy(h + 8, "WAVEfmt ", 8);
    memcpy(h + 16, &fmt_sz, 4);
    memcpy(h + 20, &pcm, 2);
    memcpy(h + 22, &ch, 2);
    memcpy(h + 24, &rate, 4);
    memcpy(h + 28, &byte_rate, 4);
    memcpy(h + 32, &align, 2);
    memcpy(h + 34, &bits, 2);
    memcpy(h + 36, "data", 4);
    memcpy(h + 40, &data_bytes, 4);
    fseek(f, 0, SEEK_SET);
    fwrite(h, 1, sizeof(h), f);
}

static void on_input_buffer(void *inUserData,
                            MyAudioQueueRef inAQ,
                            MyAQBufferRef inBuffer,
                            const void *inStartTime,
                            uint32_t inNumPacketDescs,
                            const void *inPacketDescs)
{
    (void)inStartTime;
    (void)inNumPacketDescs;
    (void)inPacketDescs;
    CaptureState *st = (CaptureState *)inUserData;
    const uint32_t n = inBuffer->mAudioDataByteSize / sizeof(int16_t);
    const int16_t *pcm = (const int16_t *)inBuffer->mAudioData;

    uint32_t pk = 0u;
    uint64_t nz = 0ULL;
    uint64_t sq = 0ULL;
    for (uint32_t i = 0u; i < n; ++i) {
        int32_t v = (int32_t)pcm[i];
        uint32_t m = (v < 0) ? (uint32_t)(-v) : (uint32_t)v;
        if (m > pk) pk = m;
        if (m != 0u) nz++;
        sq += (uint64_t)m * (uint64_t)m;
    }
    if (st->wav && n > 0u) {
        fwrite(pcm, sizeof(int16_t), n, st->wav);
    }
    atomic_fetch_add(&st->total_samples, n);
    atomic_fetch_add(&st->nz_samples, nz);
    atomic_fetch_add(&st->sum_sq, sq);
    atomic_fetch_add(&st->callbacks, 1u);
    uint32_t prev = atomic_load(&st->peak_abs);
    while (pk > prev && !atomic_compare_exchange_weak(&st->peak_abs, &prev, pk)) {}

    if (atomic_load(&st->running) && gEnqueueBuf) {
        (void)gEnqueueBuf(inAQ, inBuffer, 0, NULL);
    }
}

int main(int argc, char **argv)
{
    int secs = 3;
    int play_and_rec = 0;
    const char *wav_path = "/private/var/tmp/violin_mic_test.wav";
    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--sec") == 0 && i + 1 < argc) {
            secs = atoi(argv[++i]);
            if (secs < 1) secs = 1;
            if (secs > 30) secs = 30;
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            wav_path = argv[++i];
        } else if (strcmp(argv[i], "--play-and-record") == 0) {
            play_and_rec = 1;
        }
    }

    (void)activate_record_session(play_and_rec);

    void *at = dlopen("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox", RTLD_LAZY);
    if (!at) {
        fprintf(stderr, "ERROR: dlopen AudioToolbox failed: %s\n", dlerror());
        return 1;
    }
    fn_AQNewInput   pNewInput   = (fn_AQNewInput)dlsym(at, "AudioQueueNewInput");
    fn_AQAllocBuf   pAllocBuf   = (fn_AQAllocBuf)dlsym(at, "AudioQueueAllocateBuffer");
    fn_AQEnqueueBuf pEnqueueBuf = (fn_AQEnqueueBuf)dlsym(at, "AudioQueueEnqueueBuffer");
    fn_AQStart      pStart      = (fn_AQStart)dlsym(at, "AudioQueueStart");
    fn_AQStop       pStop       = (fn_AQStop)dlsym(at, "AudioQueueStop");
    fn_AQDispose    pDispose    = (fn_AQDispose)dlsym(at, "AudioQueueDispose");
    gEnqueueBuf = pEnqueueBuf;
    if (!pNewInput || !pAllocBuf || !pEnqueueBuf || !pStart || !pStop || !pDispose) {
        fprintf(stderr, "ERROR: missing AudioQueue symbols\n");
        return 1;
    }

    MyASBD fmt;
    memset(&fmt, 0, sizeof(fmt));
    fmt.mSampleRate = 48000.0;
    fmt.mFormatID = 0x6C70636Du; /* 'lpcm' */
    fmt.mFormatFlags = (1u << 2) | (1u << 3); /* SignedInteger | Packed */
    fmt.mBitsPerChannel = 16;
    fmt.mChannelsPerFrame = 1;
    fmt.mFramesPerPacket = 1;
    fmt.mBytesPerFrame = 2;
    fmt.mBytesPerPacket = 2;

    CaptureState st;
    memset(&st, 0, sizeof(st));
    atomic_store(&st.running, 1);
    st.wav = fopen(wav_path, "wb");
    if (st.wav) {
        write_wav_header(st.wav, 0u, 48000u);
    }

    MyAudioQueueRef aq = NULL;
    int32_t err = pNewInput(&fmt, on_input_buffer, &st, NULL, NULL, 0, &aq);
    if (err != 0 || !aq) {
        fprintf(stderr, "ERROR: AudioQueueNewInput failed status=%d\n", err);
        if (st.wav) fclose(st.wav);
        return 2;
    }

    MyAQBufferRef bufs[4];
    for (int i = 0; i < 4; ++i) {
        err = pAllocBuf(aq, 4800u * 2u, &bufs[i]);
        if (err != 0) {
            fprintf(stderr, "ERROR: AudioQueueAllocateBuffer(%d) failed status=%d\n", i, err);
            pDispose(aq, 1);
            if (st.wav) fclose(st.wav);
            return 3;
        }
        (void)pEnqueueBuf(aq, bufs[i], 0, NULL);
    }

    err = pStart(aq, NULL);
    if (err != 0) {
        fprintf(stderr, "ERROR: AudioQueueStart failed status=%d (0x%08x)\n", err, (unsigned)err);
        pDispose(aq, 1);
        if (st.wav) fclose(st.wav);
        return 4;
    }

    printf("[MIC_TEST] Recording %d s @ 48000 Hz mono S16LE -> %s ...\n", secs, wav_path);
    fflush(stdout);
    sleep((unsigned)secs);

    atomic_store(&st.running, 0);
    (void)pStop(aq, 1);
    (void)pDispose(aq, 1);

    uint64_t tot = atomic_load(&st.total_samples);
    uint64_t nz = atomic_load(&st.nz_samples);
    uint64_t sq = atomic_load(&st.sum_sq);
    uint32_t pk = atomic_load(&st.peak_abs);
    uint32_t cbs = atomic_load(&st.callbacks);
    if (st.wav) {
        write_wav_header(st.wav, (uint32_t)(tot * sizeof(int16_t)), 48000u);
        fclose(st.wav);
    }

    double rms = (tot > 0ULL) ? sqrt((double)sq / (double)tot) : 0.0;
    double dbfs = (rms > 0.0) ? (20.0 * log10(rms / 32768.0)) : -120.0;
    printf("MIC_TEST_RESULT callbacks=%u samples=%llu nz=%llu peak=%u rms=%.1f dbfs=%.1f wav=%s\n",
           cbs, (unsigned long long)tot, (unsigned long long)nz, pk, rms, dbfs, wav_path);
    return (tot > 0ULL) ? 0 : 5;
}
