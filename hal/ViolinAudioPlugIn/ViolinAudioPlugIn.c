/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * ViolinAudioPlugInV17.c (v1.7) — iPadOS 27.0.1 (24A446 arm64e) CoreAudio AudioServerPlugIn HAL
 *                                 for Xiaomi Pad 7S Pro (violin / O81A / XRING O1 @ 38.4 MHz).
 *
 * v1.7 Upgrades over v1.6:
 *   - Decouples microphone input lifecycle from playback StartIO():
 *       * StartIO() starts output ONLY (zero TDM9/CS47L92 power/IPC impact on pure playback).
 *       * First DoIOOperation(kAudioServerPlugInIOOperationReadInput) lazily triggers
 *         ViolinAudioStartInput asynchronously via libdispatch (zero RT audio thread blocking).
 *       * StopIO() and 2.0-second ReadInput idle timeout cleanly call ViolinAudioStopInput.
 *   - 100% preserves RED-7 (0 AudioConvertHostTimeToNanos), 9/9 DSC clock patch, 'thun' lock,
 *     v1.6 WriteMix gain slew, and v1.5-diag shared control-page telemetry.
 */
#include "AudioServerPlugInCompat.h"
#include "ViolinAudioAbi.h"
#include "ViolinAudioHalCoreV16.h"
#include "ViolinAudioHalStatsCore.h"
#include "XringCoreAudioClockCore.h"

#include <CoreFoundation/CoreFoundation.h>
#include <dispatch/dispatch.h>

#include <TargetConditionals.h>
#include <dlfcn.h>
#include <errno.h>
#include <execinfo.h>
#include <sched.h>
#include <unistd.h>
#if __has_feature(ptrauth_calls)
#include <ptrauth.h>
#endif
#include <IOKit/IOKitLib.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <mach/thread_policy.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <math.h>
#include <os/log.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>

enum {
    kPlugIn    = kAudioObjectPlugInObject,
    kDevice    = 2,
    kOutStream = 3,
    kInStream  = 4,
    kVolume    = 5,
    kInVolume  = 6
};

#define kPlugInBundleID "org.unixnu.violin.audio"
#define kDeviceUID      "ViolinAudioDevice"
#define kModelUID       "ViolinAudioModel"

static const Float64 kRate       = (Float64)VIOLIN_AUDIO_RATE;
static const UInt32  kZeroPeriod = VIOLIN_AUDIO_RING_FRAMES;

static AudioServerPlugInHostRef gHost;
static pthread_mutex_t          gLock = PTHREAD_MUTEX_INITIALIZER;
static atomic_uint              gRefs = 1u;
static io_connect_t             gConnect;
static ViolinAudioControl      *gControl;
static int16_t                 *gOut;
static int16_t                 *gIn;
static UInt32                   gIoUsers;
static _Atomic(UInt32)          gInState = 0u; /* 0=off, 1=starting, 2=active */
static _Atomic(uint64_t)        gLastReadInputHost = 0ULL;
static _Atomic(Float32)         gVolume   = 1.0f;
static _Atomic(Float32)         gInVolume = VIOLIN_HAL_MIC_DEFAULT_SCALAR;
static uint64_t                 gTicksPerFrameQ32 = XRING_O1_TICKS_PER_FRAME_Q32_48K;
static uint64_t                 gZeroOrigin;
static uint64_t                 gZeroSeed;
static mach_timebase_info_data_t gTimebase;
static ViolinAudioHalStats     *gStats;

static void setHostClock(void);

/* ---- Kernel Service Connection ---- */
static int mapType(uint32_t type, void **out)
{
    mach_vm_address_t address = 0;
    mach_vm_size_t size = 0;
    if (IOConnectMapMemory64(gConnect, type, mach_task_self(), &address, &size, kIOMapAnywhere) != kIOReturnSuccess) {
        return -1;
    }
    *out = (void *)(uintptr_t)address;
    return 0;
}

static int connectService(void)
{
    if (gControl != NULL) {
        return 0;
    }
    io_service_t service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching(VIOLIN_AUDIO_SERVICE_CLASS));
    if (!service) {
        return -1;
    }
    kern_return_t kr = IOServiceOpen(service, mach_task_self(), 0, &gConnect);
    IOObjectRelease(service);
    if (kr != KERN_SUCCESS) {
        return -1;
    }
    void *control = NULL, *out = NULL, *in = NULL;
    if (mapType(ViolinAudioMemoryControl, &control) ||
        mapType(ViolinAudioMemoryOutput, &out) ||
        mapType(ViolinAudioMemoryInput, &in)) {
        IOServiceClose(gConnect);
        gConnect = 0;
        return -1;
    }
    ViolinAudioControl *c = (ViolinAudioControl *)control;
    if (c->magic != VIOLIN_AUDIO_MAGIC || c->version != VIOLIN_AUDIO_VERSION) {
        IOServiceClose(gConnect);
        gConnect = 0;
        return -1;
    }
    gOut = (int16_t *)out;
    gIn = (int16_t *)in;
    gStats = vah_stats_from_page(control);
    vah_attach(gStats, VAH_HAL_VERSION);
    gControl = c;
    if (c->ticks_per_frame_q32 != 0ULL) {
        gTicksPerFrameQ32 = c->ticks_per_frame_q32;
    }
    setHostClock();
    return 0;
}

static void clientBundleTail(const AudioServerPlugInClientInfo *c, char *buf, size_t cap)
{
    buf[0] = '\0';
    if (c && c->mBundleID && cap > 1u) {
        if (!CFStringGetCString(c->mBundleID, buf, (CFIndex)cap, kCFStringEncodingUTF8)) {
            buf[0] = '\0';
        }
    }
}

static kern_return_t callSelector(uint32_t selector)
{
    return gConnect ? IOConnectCallScalarMethod(gConnect, selector, NULL, 0, NULL, NULL) : KERN_FAILURE;
}

static void asyncStartInputWorker(void *ctx)
{
    (void)ctx;
    pthread_mutex_lock(&gLock);
    if (gIoUsers > 0u && atomic_load_explicit(&gInState, memory_order_acquire) == 1u) {
        if (callSelector(ViolinAudioStartInput) == KERN_SUCCESS) {
            atomic_store_explicit(&gInState, 2u, memory_order_release);
        } else {
            atomic_store_explicit(&gInState, 0u, memory_order_release);
        }
    } else if (gIoUsers == 0u) {
        atomic_store_explicit(&gInState, 0u, memory_order_release);
    }
    pthread_mutex_unlock(&gLock);
}

static void asyncStopInputWorker(void *ctx)
{
    (void)ctx;
    pthread_mutex_lock(&gLock);
    if (atomic_load_explicit(&gInState, memory_order_acquire) == 0u) {
        (void)callSelector(ViolinAudioStopInput);
    }
    pthread_mutex_unlock(&gLock);
}

static void setHostClock(void)
{
    if (!gControl) {
        return;
    }
    ViolinAudioDiag *diag = (ViolinAudioDiag *)((uint8_t *)gControl + VIOLIN_AUDIO_DIAG_OFFSET);
    if (gTimebase.denom == 0u) {
        mach_timebase_info(&gTimebase);
    }
    diag->tb_numer = gTimebase.numer;
    diag->tb_denom = gTimebase.denom;

    void *const signed_sym = dlsym(RTLD_DEFAULT, "AudioGetHostClockFrequency");
#if __has_feature(ptrauth_calls)
    const uintptr_t sym = (uintptr_t)ptrauth_strip(signed_sym, ptrauth_key_function_pointer);
    Float64 (*frequency)(void) = (Float64 (*)(void))signed_sym;
#else
    const uintptr_t sym = (uintptr_t)signed_sym & (((uintptr_t)1u << 47) - 1u);
    Float64 (*frequency)(void) = (Float64 (*)(void))sym;
#endif
    if (!sym) {
        diag->host_clock_result = -1;
        return;
    }
    const uint32_t *code = (const uint32_t *)sym;
    uint64_t ca_const_va = 0ULL;
    if (xring_clk_decode_adrp_ldr_d0((uint64_t)sym, code[0], code[1], &ca_const_va) != XRING_CLK_OK) {
        diag->host_clock_result = -2;
        return;
    }
    const kern_return_t kr = IOConnectCallScalarMethod(gConnect, ViolinAudioSetHostClock, &ca_const_va, 1u, NULL, NULL);
    diag->host_clock_result = kr;
    diag->host_clock = (uint32_t)frequency();

    uint64_t pool_vas[2] = { 0ULL, 0ULL };
    if (violin_audio_derive_24a446_secondary_vas(ca_const_va, &pool_vas[0], &pool_vas[1]) == 0) {
        uint64_t out_vals[2] = { 0ULL, 0ULL };
        uint32_t out_cnt = 2u;
        const kern_return_t pr = IOConnectCallScalarMethod(
            gConnect, ViolinAudioProbeClockPools, pool_vas, 2u, out_vals, &out_cnt);
        diag->at_const_va = pool_vas[0];
        diag->atc_const_va = pool_vas[1];
        diag->at_pool_result = pr;
        if (pr == KERN_SUCCESS && out_cnt >= 2u) {
            diag->at_const_bits = out_vals[0];
            diag->atc_const_bits = out_vals[1];
        }
    }
}

/* ---- Helpers ---- */
static AudioStreamBasicDescription makeFormat(UInt32 channels)
{
    AudioStreamBasicDescription f;
    memset(&f, 0, sizeof(f));
    f.mSampleRate       = kRate;
    f.mFormatID         = kAudioFormatLinearPCM;
    f.mFormatFlags      = kAudioFormatFlagIsFloat | kAudioFormatFlagsNativeEndian | kAudioFormatFlagIsPacked;
    f.mBytesPerPacket   = 4u * channels;
    f.mFramesPerPacket  = 1u;
    f.mBytesPerFrame    = 4u * channels;
    f.mChannelsPerFrame = channels;
    f.mBitsPerChannel   = 32u;
    return f;
}

#define REPLY(type, value) do { \
    if (inDataSize < sizeof(type)) return kAudioHardwareBadPropertySizeError; \
    *(type *)outData = (value); \
    *outDataSize = (UInt32)sizeof(type); \
    return 0; \
} while (0)

#define REPLY_STR(text) REPLY(CFStringRef, CFSTR(text))

static UInt32 latencyFrames(AudioObjectPropertyScope scope)
{
    if (scope == kAudioObjectPropertyScopeInput) {
        return VIOLIN_HAL_IN_LATENCY_FRAMES;
    }
    return gControl ? gControl->lead_frames : VIOLIN_AUDIO_DEFAULT_LEAD_FRAMES;
}

static UInt32 safetyFrames(AudioObjectPropertyScope scope)
{
    if (scope == kAudioObjectPropertyScopeInput) {
        return VIOLIN_HAL_IN_SAFETY_FRAMES;
    }
    return latencyFrames(scope) + 2u * VIOLIN_AUDIO_PERIOD_FRAMES;
}

static uint64_t hostDeltaToFrames(uint64_t delta_ticks)
{
    if (gTicksPerFrameQ32 == 0ULL) {
        return 0ULL;
    }
    if ((gTicksPerFrameQ32 & 0xFFFFFFFFULL) == 0ULL) {
        uint64_t tpf = gTicksPerFrameQ32 >> 32;
        return tpf ? (delta_ticks / tpf) : 0ULL;
    }
    return (uint64_t)xring_clk_u128_div(((__uint128_t)delta_ticks) << 32, (__uint128_t)gTicksPerFrameQ32);
}

static void keepImageResident(void)
{
    Dl_info info;
    if (!dladdr((const void *)&keepImageResident, &info) || !info.dli_fbase) {
        return;
    }
    const struct mach_header_64 *header = (const struct mach_header_64 *)info.dli_fbase;
    if (header->magic != MH_MAGIC_64) {
        return;
    }
    intptr_t slide = 0;
    const struct load_command *cmd = (const struct load_command *)(header + 1);
    const struct load_command *first = cmd;
    for (uint32_t i = 0u; i < header->ncmds; ++i, cmd = (const struct load_command *)((const uint8_t *)cmd + cmd->cmdsize)) {
        const struct segment_command_64 *seg = (const struct segment_command_64 *)cmd;
        if (cmd->cmd == LC_SEGMENT_64 && strcmp(seg->segname, "__TEXT") == 0) {
            slide = (intptr_t)header - (intptr_t)seg->vmaddr;
        }
    }
    cmd = first;
    for (uint32_t i = 0u; i < header->ncmds; ++i, cmd = (const struct load_command *)((const uint8_t *)cmd + cmd->cmdsize)) {
        const struct segment_command_64 *seg = (const struct segment_command_64 *)cmd;
        if (cmd->cmd != LC_SEGMENT_64 || !seg->vmsize || strcmp(seg->segname, "__LINKEDIT") == 0) {
            continue;
        }
        (void)mlock((const void *)(uintptr_t)(seg->vmaddr + (uint64_t)slide), (size_t)seg->vmsize);
    }
}

/* ---- IUnknown & Lifecycle ---- */
static HRESULT QueryInterface(void *self, REFIID uuid, LPVOID *out);
static ULONG AddRef(void *self) { (void)self; return atomic_fetch_add(&gRefs, 1u) + 1u; }
static ULONG Release(void *self)
{
    (void)self;
    UInt32 r = atomic_load(&gRefs);
    if (r) {
        r = atomic_fetch_sub(&gRefs, 1u) - 1u;
    }
    return r;
}

static OSStatus Initialize(AudioServerPlugInDriverRef d, AudioServerPlugInHostRef host)
{
    (void)d;
    keepImageResident();
    gHost = host;
    pthread_mutex_lock(&gLock);
    const int rc = connectService();
    pthread_mutex_unlock(&gLock);
    os_log_error(OS_LOG_DEFAULT, "ViolinAudio v1.7: loaded (thun locked + lazy mic), service %{public}s",
                 rc ? "not connected" : "connected");
    if (gControl) {
        ViolinAudioDiag *diag = (ViolinAudioDiag *)((uint8_t *)gControl + VIOLIN_AUDIO_DIAG_OFFSET);
        diag->loads += 1u;
        diag->volume_milli = (UInt32)(atomic_load_explicit(&gVolume, memory_order_relaxed) * 1000.0f);
    }
    return 0;
}

static OSStatus CreateDevice(AudioServerPlugInDriverRef d, CFDictionaryRef desc, const AudioServerPlugInClientInfo *c, AudioObjectID *o)
{
    (void)d; (void)desc; (void)c; (void)o;
    return kAudioHardwareUnsupportedOperationError;
}
static OSStatus DestroyDevice(AudioServerPlugInDriverRef d, AudioObjectID o)
{
    (void)d; (void)o;
    return kAudioHardwareUnsupportedOperationError;
}
static OSStatus AddDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID o, const AudioServerPlugInClientInfo *c)
{
    (void)d; (void)o;
    char bundle[160];
    clientBundleTail(c, bundle, sizeof(bundle));
    vah_record_client(gStats, 1, c ? c->mClientID : 0u, c ? (int32_t)c->mProcessID : -1, bundle);
    return 0;
}
static OSStatus RemoveDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID o, const AudioServerPlugInClientInfo *c)
{
    (void)d; (void)o;
    vah_record_client(gStats, 0, c ? c->mClientID : 0u, c ? (int32_t)c->mProcessID : -1, NULL);
    return 0;
}
static OSStatus PerformDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID o, UInt64 a, void *i)
{
    (void)d; (void)o; (void)a; (void)i;
    vah_record_cfg(gStats, 0);
    return 0;
}
static OSStatus AbortDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID o, UInt64 a, void *i)
{
    (void)d; (void)o; (void)a; (void)i;
    vah_record_cfg(gStats, 1);
    return 0;
}

/* ---- Properties ---- */
static Boolean HasProperty(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a);
static OSStatus GetPropertyDataSize(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                    const AudioObjectPropertyAddress *a, UInt32 qs, const void *q, UInt32 *size);
static OSStatus GetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                const AudioObjectPropertyAddress *a, UInt32 qs, const void *q,
                                UInt32 inDataSize, UInt32 *outDataSize, void *outData);

static void traceProp(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 kind, OSStatus r)
{
    if (!gControl) return;
    ViolinAudioTrace *tr = (ViolinAudioTrace *)((uint8_t *)gControl + VIOLIN_AUDIO_TRACE_OFFSET);
    const UInt32 info = ((UInt32)o << 24) | ((a->mScope >> 24) << 16) | kind | (r ? 2u : 0u);
    const UInt32 n = tr->count < VIOLIN_AUDIO_TRACE_SLOTS ? tr->count : VIOLIN_AUDIO_TRACE_SLOTS;
    for (UInt32 i = 0u; i < n; ++i) {
        if (tr->entry[i][0] == a->mSelector && tr->entry[i][1] == info) return;
    }
    if (n < VIOLIN_AUDIO_TRACE_SLOTS) {
        tr->entry[n][0] = a->mSelector;
        tr->entry[n][1] = info;
        tr->count = n + 1u;
    }
}

static OSStatus IsPropertySettable(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                   const AudioObjectPropertyAddress *a, Boolean *out)
{
    *out = ((o == kVolume || o == kInVolume) &&
            (a->mSelector == kAudioLevelControlPropertyScalarValue ||
             a->mSelector == kAudioLevelControlPropertyDecibelValue)) ||
           ((o == kOutStream || o == kInStream) &&
            (a->mSelector == kAudioStreamPropertyVirtualFormat ||
             a->mSelector == kAudioStreamPropertyPhysicalFormat ||
             a->mSelector == kAudioStreamPropertyIsActive)) ||
           (o == kDevice && a->mSelector == kAudioDevicePropertyNominalSampleRate);
    return HasProperty(d, o, pid, a) ? 0 : kAudioHardwareUnknownPropertyError;
}

static OSStatus setPropertyImpl(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 size, const void *data)
{
    if (o == kVolume && size >= sizeof(Float32)) {
        Float32 raw = *(const Float32 *)data;
        if (!isfinite(raw)) {
            return kAudioHardwareIllegalOperationError;
        }
        Float32 scalar = 0.0f;
        if (a->mSelector == kAudioLevelControlPropertyDecibelValue) {
            scalar = violin_hal_vol_db_to_scalar(raw);
        } else if (a->mSelector == kAudioLevelControlPropertyScalarValue) {
            (void)violin_hal_validate_scalar(raw, &scalar);
        } else {
            return kAudioHardwareUnknownPropertyError;
        }
        atomic_store_explicit(&gVolume, scalar, memory_order_release);
        if (gControl) {
            ViolinAudioDiag *diag = (ViolinAudioDiag *)((uint8_t *)gControl + VIOLIN_AUDIO_DIAG_OFFSET);
            diag->volume_milli = (UInt32)(scalar * 1000.0f);
            diag->volume_sets += 1u;
            __atomic_store_n(&gControl->volume_gain_q24,
                             (uint32_t)(violin_hal_vol_linear_gain(scalar) * 16777216.0f),
                             __ATOMIC_RELEASE);
        }
        if (gHost && gHost->PropertiesChanged) {
            const AudioObjectPropertyAddress changed[2] = {
                { kAudioLevelControlPropertyScalarValue,  kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain },
                { kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain }
            };
            gHost->PropertiesChanged(gHost, kVolume, 2u, changed);
        }
        return 0;
    }
    if (o == kInVolume && size >= sizeof(Float32)) {
        Float32 raw = *(const Float32 *)data;
        if (!isfinite(raw)) {
            return kAudioHardwareIllegalOperationError;
        }
        Float32 scalar = 0.0f;
        if (a->mSelector == kAudioLevelControlPropertyDecibelValue) {
            scalar = violin_hal_mic_db_to_scalar(raw);
        } else if (a->mSelector == kAudioLevelControlPropertyScalarValue) {
            (void)violin_hal_validate_scalar(raw, &scalar);
        } else {
            return kAudioHardwareUnknownPropertyError;
        }
        atomic_store_explicit(&gInVolume, scalar, memory_order_release);
        if (gHost && gHost->PropertiesChanged) {
            const AudioObjectPropertyAddress changed[2] = {
                { kAudioLevelControlPropertyScalarValue,  kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain },
                { kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain }
            };
            gHost->PropertiesChanged(gHost, kInVolume, 2u, changed);
        }
        return 0;
    }
    if ((o == kOutStream || o == kInStream) &&
        (a->mSelector == kAudioStreamPropertyVirtualFormat || a->mSelector == kAudioStreamPropertyPhysicalFormat)) {
        const AudioStreamBasicDescription *f = (const AudioStreamBasicDescription *)data;
        return (size >= sizeof(*f) && f->mSampleRate == kRate && f->mChannelsPerFrame == (o == kOutStream ? 2u : 1u))
             ? 0 : kAudioDeviceUnsupportedFormatError;
    }
    if (o == kDevice && a->mSelector == kAudioDevicePropertyNominalSampleRate) {
        return (size >= sizeof(Float64) && *(const Float64 *)data == kRate) ? 0 : kAudioDeviceUnsupportedFormatError;
    }
    if ((o == kOutStream || o == kInStream) && a->mSelector == kAudioStreamPropertyIsActive) {
        return size >= sizeof(UInt32) ? 0 : kAudioHardwareBadPropertySizeError;
    }
    return kAudioHardwareUnknownPropertyError;
}

static OSStatus SetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                const AudioObjectPropertyAddress *a, UInt32 qs, const void *q,
                                UInt32 size, const void *data)
{
    (void)d; (void)pid; (void)qs; (void)q;
    const OSStatus r = setPropertyImpl(o, a, size, data);
    traceProp(o, a, 1u, r);
    return r;
}

static Boolean HasProperty(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid, const AudioObjectPropertyAddress *a)
{
    UInt32 size = 0u;
    return GetPropertyDataSize(d, o, pid, a, 0u, NULL, &size) == 0;
}

static OSStatus GetPropertyDataSize(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                    const AudioObjectPropertyAddress *a, UInt32 qs, const void *q, UInt32 *size)
{
    UInt8 scratch[1024];
    UInt32 written = 0u;
    OSStatus r = GetPropertyData(d, o, pid, a, qs, q, sizeof(scratch), &written, scratch);
    if (r == 0) *size = written;
    return r;
}

static UInt32 listObjects(AudioObjectID o, AudioObjectPropertyScope scope, AudioObjectID *list)
{
    UInt32 n = 0u;
    if (o == kPlugIn) {
        list[n++] = kDevice;
    } else if (o == kDevice) {
        if (scope != kAudioObjectPropertyScopeInput)  list[n++] = kOutStream;
        if (scope != kAudioObjectPropertyScopeOutput) list[n++] = kInStream;
        if (scope != kAudioObjectPropertyScopeInput)  list[n++] = kVolume;
        if (scope != kAudioObjectPropertyScopeOutput) list[n++] = kInVolume;
    }
    return n;
}

static OSStatus propertyDataImpl(AudioObjectID o, const AudioObjectPropertyAddress *a, UInt32 qs, const void *q,
                                 UInt32 inDataSize, UInt32 *outDataSize, void *outData)
{
    const AudioObjectPropertySelector s = a->mSelector;
    if (o <= kInVolume && (s == kAudioObjectPropertyCustomPropertyInfoList ||
        ((s == kAudioPlugInPropertyBoxList || s == kAudioPlugInPropertyClockDeviceList) && o == kPlugIn) ||
        (s == 'taps' && (o == kOutStream || o == kInStream)))) {
        *outDataSize = 0u;
        return 0;
    }
    switch (o) {
    case kPlugIn:
        switch (s) {
        case kAudioObjectPropertyBaseClass:    REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass:        REPLY(AudioClassID, kAudioPlugInClassID);
        case kAudioObjectPropertyOwner:        REPLY(AudioObjectID, kAudioObjectUnknown);
        case kAudioObjectPropertyManufacturer: REPLY_STR("UniXNU");
        case kAudioObjectPropertyOwnedObjects:
        case kAudioPlugInPropertyDeviceList:
            if (inDataSize < sizeof(AudioObjectID)) { *outDataSize = 0u; return 0; }
            ((AudioObjectID *)outData)[0] = kDevice;
            *outDataSize = (UInt32)sizeof(AudioObjectID);
            return 0;
        case kAudioPlugInPropertyTranslateUIDToDevice: {
            CFStringRef uid = (qs >= sizeof(CFStringRef) && q) ? *(const CFStringRef *)q : NULL;
            REPLY(AudioObjectID, (uid && CFStringCompare(uid, CFSTR(kDeviceUID), 0) == kCFCompareEqualTo) ? kDevice : kAudioObjectUnknown);
        }
        case kAudioPlugInPropertyResourceBundle: REPLY_STR("");
        default: return kAudioHardwareUnknownPropertyError;
        }
    case kDevice:
        switch (s) {
        case kAudioObjectPropertyBaseClass:         REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass:             REPLY(AudioClassID, kAudioDeviceClassID);
        case kAudioObjectPropertyOwner:             REPLY(AudioObjectID, kPlugIn);
        case kAudioObjectPropertyName:              REPLY_STR("Speaker");
        case kAudioObjectPropertyManufacturer:      REPLY_STR("UniXNU");
        case kAudioDevicePropertyDeviceUID:         REPLY_STR(kDeviceUID);
        case kAudioDevicePropertyModelUID:          REPLY_STR(kModelUID);
        case kAudioObjectPropertyModelName:         REPLY_STR("Speaker");
        case kAudioObjectPropertySerialNumber:      REPLY_STR("O81A-0001");
        case kAudioObjectPropertyFirmwareVersion:   REPLY_STR("1.7");
        case kAudioObjectPropertyIdentify:          REPLY(UInt32, 0u);
        case 'accs':                                REPLY(UInt32, 0u);
        case 'auto':                                REPLY(UInt32, 0u);
        case kAudioObjectPropertyElementName:       REPLY_STR("");
        case kAudioDevicePropertyConfigurationApplication: REPLY_STR("com.apple.Preferences");
        case kAudioDevicePropertyTransportType:     REPLY(UInt32, kAudioDeviceTransportTypeThunderbolt);
        case kAudioDevicePropertyRelatedDevices:    REPLY(AudioObjectID, kDevice);
        case kAudioDevicePropertyClockDomain:       REPLY(UInt32, 0u);
        case kAudioDevicePropertyDeviceIsAlive:     REPLY(UInt32, 1u);
        case kAudioDevicePropertyDeviceIsRunning:   REPLY(UInt32, gIoUsers > 0u ? 1u : 0u);
        case kAudioDevicePropertyDeviceCanBeDefaultDevice:       REPLY(UInt32, 1u);
        case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice: REPLY(UInt32, 1u);
        case kAudioDevicePropertyLatency:           REPLY(UInt32, latencyFrames(a->mScope));
        case kAudioDevicePropertySafetyOffset:      REPLY(UInt32, safetyFrames(a->mScope));
        case kAudioDevicePropertyNominalSampleRate: REPLY(Float64, kRate);
        case kAudioDevicePropertyAvailableNominalSampleRates: {
            AudioValueRange vr = { kRate, kRate };
            REPLY(AudioValueRange, vr);
        }
        case kAudioDevicePropertyIsHidden:          REPLY(UInt32, 0u);
        case kAudioDevicePropertyZeroTimeStampPeriod: REPLY(UInt32, kZeroPeriod);
        case kAudioDevicePropertyClockIsStable:     REPLY(UInt32, 1u);
        case kAudioDevicePropertyClockAlgorithm:    REPLY(UInt32, kAudioDeviceClockAlgorithmRaw);
        case kAudioDevicePropertyPreferredChannelsForStereo:
            if (inDataSize < 2u * sizeof(UInt32)) return kAudioHardwareBadPropertySizeError;
            ((UInt32 *)outData)[0] = 1u;
            ((UInt32 *)outData)[1] = (a->mScope == kAudioObjectPropertyScopeInput) ? 1u : 2u;
            *outDataSize = (UInt32)(2u * sizeof(UInt32));
            return 0;
        case kAudioDevicePropertyPreferredChannelLayout: {
            const UInt32 ch = (a->mScope == kAudioObjectPropertyScopeInput) ? 1u : 2u;
            const UInt32 bytes = (UInt32)(offsetof(AudioChannelLayout, mChannelDescriptions) + ch * sizeof(AudioChannelDescription));
            if (inDataSize < bytes) return kAudioHardwareBadPropertySizeError;
            AudioChannelLayout *l = (AudioChannelLayout *)outData;
            memset(l, 0, bytes);
            l->mChannelLayoutTag = kAudioChannelLayoutTag_UseChannelDescriptions;
            l->mNumberChannelDescriptions = ch;
            l->mChannelDescriptions[0].mChannelLabel = (ch == 1u) ? kAudioChannelLabel_Mono : kAudioChannelLabel_Left;
            if (ch == 2u) l->mChannelDescriptions[1].mChannelLabel = kAudioChannelLabel_Right;
            *outDataSize = bytes;
            return 0;
        }
        case kAudioObjectPropertyOwnedObjects:
        case kAudioDevicePropertyStreams:
        case kAudioObjectPropertyControlList: {
            AudioObjectID list[4];
            UInt32 n = listObjects(kDevice, a->mScope, list), out = 0u;
            for (UInt32 i = 0u; i < n; ++i) {
                const bool isCtrl = (list[i] == kVolume || list[i] == kInVolume);
                if (s == kAudioDevicePropertyStreams && isCtrl) continue;
                if (s == kAudioObjectPropertyControlList && !isCtrl) continue;
                if ((out + 1u) * sizeof(AudioObjectID) > inDataSize) break;
                ((AudioObjectID *)outData)[out++] = list[i];
            }
            *outDataSize = out * (UInt32)sizeof(AudioObjectID);
            return 0;
        }
        default: return kAudioHardwareUnknownPropertyError;
        }
    case kOutStream:
    case kInStream: {
        const UInt32 ch = (o == kOutStream) ? 2u : 1u;
        switch (s) {
        case kAudioObjectPropertyBaseClass: REPLY(AudioClassID, kAudioObjectClassID);
        case kAudioObjectPropertyClass:     REPLY(AudioClassID, kAudioStreamClassID);
        case kAudioObjectPropertyOwner:     REPLY(AudioObjectID, kDevice);
        case kAudioObjectPropertyName:      if (o == kOutStream) REPLY_STR("Speaker"); REPLY_STR("Microphone");
        case kAudioObjectPropertyOwnedObjects: *outDataSize = 0u; return 0;
        case kAudioStreamPropertyIsActive:     REPLY(UInt32, 1u);
        case kAudioStreamPropertyDirection:    REPLY(UInt32, o == kInStream ? 1u : 0u);
        case kAudioStreamPropertyTerminalType: REPLY(UInt32, o == kOutStream ? kAudioStreamTerminalTypeSpeaker : kAudioStreamTerminalTypeMicrophone);
        case kAudioStreamPropertyStartingChannel: REPLY(UInt32, 1u);
        case kAudioStreamPropertyLatency:         REPLY(UInt32, 0u);
        case kAudioStreamPropertyVirtualFormat:
        case kAudioStreamPropertyPhysicalFormat:  REPLY(AudioStreamBasicDescription, makeFormat(ch));
        case kAudioStreamPropertyAvailableVirtualFormats:
        case kAudioStreamPropertyAvailablePhysicalFormats: {
            AudioStreamRangedDescription r = { makeFormat(ch), { kRate, kRate } };
            REPLY(AudioStreamRangedDescription, r);
        }
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kVolume: {
        const Float32 cur = atomic_load_explicit(&gVolume, memory_order_acquire);
        switch (s) {
        case kAudioObjectPropertyBaseClass:      REPLY(AudioClassID, kAudioLevelControlClassID);
        case kAudioObjectPropertyClass:          REPLY(AudioClassID, kAudioVolumeControlClassID);
        case kAudioObjectPropertyOwner:          REPLY(AudioObjectID, kDevice);
        case kAudioObjectPropertyOwnedObjects:   *outDataSize = 0u; return 0;
        case kAudioControlPropertyScope:         REPLY(AudioObjectPropertyScope, kAudioObjectPropertyScopeOutput);
        case kAudioControlPropertyElement:       REPLY(AudioObjectPropertyElement, kAudioObjectPropertyElementMain);
        case kAudioLevelControlPropertyScalarValue:  REPLY(Float32, cur);
        case kAudioLevelControlPropertyDecibelValue: REPLY(Float32, violin_hal_vol_scalar_to_db(cur));
        case kAudioLevelControlPropertyDecibelRange: {
            AudioValueRange vr = { VIOLIN_HAL_VOL_MIN_DB, 0.0 };
            REPLY(AudioValueRange, vr);
        }
        case kAudioLevelControlPropertyConvertScalarToDecibels:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = violin_hal_vol_scalar_to_db(*(Float32 *)outData);
            *outDataSize = (UInt32)sizeof(Float32);
            return 0;
        case kAudioLevelControlPropertyConvertDecibelsToScalar:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = violin_hal_vol_db_to_scalar(*(Float32 *)outData);
            *outDataSize = (UInt32)sizeof(Float32);
            return 0;
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    case kInVolume: {
        const Float32 cur = atomic_load_explicit(&gInVolume, memory_order_acquire);
        switch (s) {
        case kAudioObjectPropertyBaseClass:      REPLY(AudioClassID, kAudioLevelControlClassID);
        case kAudioObjectPropertyClass:          REPLY(AudioClassID, kAudioVolumeControlClassID);
        case kAudioObjectPropertyOwner:          REPLY(AudioObjectID, kDevice);
        case kAudioObjectPropertyOwnedObjects:   *outDataSize = 0u; return 0;
        case kAudioControlPropertyScope:         REPLY(AudioObjectPropertyScope, kAudioObjectPropertyScopeInput);
        case kAudioControlPropertyElement:       REPLY(AudioObjectPropertyElement, kAudioObjectPropertyElementMain);
        case kAudioLevelControlPropertyScalarValue:  REPLY(Float32, cur);
        case kAudioLevelControlPropertyDecibelValue: REPLY(Float32, violin_hal_mic_scalar_to_db(cur));
        case kAudioLevelControlPropertyDecibelRange: {
            AudioValueRange vr = { VIOLIN_HAL_MIC_MIN_DB, VIOLIN_HAL_MIC_MAX_DB };
            REPLY(AudioValueRange, vr);
        }
        case kAudioLevelControlPropertyConvertScalarToDecibels:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = violin_hal_mic_scalar_to_db(*(Float32 *)outData);
            *outDataSize = (UInt32)sizeof(Float32);
            return 0;
        case kAudioLevelControlPropertyConvertDecibelsToScalar:
            if (inDataSize < sizeof(Float32)) return kAudioHardwareBadPropertySizeError;
            *(Float32 *)outData = violin_hal_mic_db_to_scalar(*(Float32 *)outData);
            *outDataSize = (UInt32)sizeof(Float32);
            return 0;
        default: return kAudioHardwareUnknownPropertyError;
        }
    }
    default:
        return kAudioHardwareBadObjectError;
    }
}

static OSStatus GetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID o, pid_t pid,
                                const AudioObjectPropertyAddress *a, UInt32 qs, const void *q,
                                UInt32 inDataSize, UInt32 *outDataSize, void *outData)
{
    (void)d;
    const OSStatus r = propertyDataImpl(o, a, qs, q, inDataSize, outDataSize, outData);
    traceProp(o, a, 0u, r);
    if (r == kAudioHardwareUnknownPropertyError) {
        static UInt64 seen[128];
        static atomic_uint count;
        const UInt64 key = ((UInt64)o << 56) ^ ((UInt64)a->mSelector << 24) ^ a->mScope;
        unsigned n = atomic_load(&count);
        for (unsigned i = 0u; i < n && i < 128u; ++i) {
            if (seen[i] == key) return r;
        }
        n = atomic_fetch_add(&count, 1u);
        if (n < 128u) seen[n] = key;
        const UInt32 v = a->mSelector, sc = a->mScope;
        if (gControl && n < VIOLIN_AUDIO_DIAG_SLOTS) {
            ViolinAudioDiag *diag = (ViolinAudioDiag *)((uint8_t *)gControl + VIOLIN_AUDIO_DIAG_OFFSET);
            diag->selector[n] = v;
            diag->where[n] = ((UInt32)o << 24) | (sc >> 24);
            diag->count = n + 1u;
        }
        os_log_error(OS_LOG_DEFAULT, "ViolinAudio: unknown prop obj=%u sel='%c%c%c%c' pid=%d",
                     o, (char)(v >> 24), (char)(v >> 16), (char)(v >> 8), (char)v, pid);
    }
    return r;
}

/* ---- IO Engine (RED-7: Pure mach_absolute_time + 128-bit Q32.32 integer math) ---- */
static OSStatus StartIO(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client)
{
    (void)d;
    if (o != kDevice) return kAudioHardwareBadObjectError;
    pthread_mutex_lock(&gLock);
    OSStatus r = 0;
    if (gIoUsers == 0u) {
        if (connectService() != 0 || !gControl) {
            r = kAudioHardwareNotRunningError;
        } else {
            setHostClock();
            if (callSelector(ViolinAudioStartOutput) != KERN_SUCCESS) {
                r = kAudioHardwareNotRunningError;
            } else {
                /* v1.7: DO NOT start microphone input unconditionally here; lazy-started on first ReadInput */
                atomic_store_explicit(&gInState, 0u, memory_order_release);
                atomic_store_explicit(&gLastReadInputHost, 0ULL, memory_order_release);
                const uint64_t host = mach_absolute_time();
                const uint64_t anchor = gControl->out_anchor_host;
                gZeroOrigin = (host > anchor) ? hostDeltaToFrames(host - anchor) : 0ULL;
                gZeroSeed++;
            }
        }
    }
    if (r == 0) gIoUsers++;
    if (gStats) {
        if (gStats->start_bt_count == 0u) {
            gStats->start_bt_off[0] = 0u;
            gStats->start_bt_off[1] = 0u;
            gStats->start_bt_off[2] = 0u;
            gStats->start_bt_off[3] = 0u;
            gStats->start_pid = (int32_t)getpid();
        }
        uint32_t total_threads = 0u;
        uint32_t rt_threads = 0u;
        thread_act_array_t tlist = NULL;
        mach_msg_type_number_t tcnt = 0u;
        if (task_threads(mach_task_self(), &tlist, &tcnt) == KERN_SUCCESS && tlist) {
            total_threads = (uint32_t)tcnt;
            for (mach_msg_type_number_t ti = 0u; ti < tcnt; ++ti) {
                thread_time_constraint_policy_data_t tcp;
                mach_msg_type_number_t pcnt = THREAD_TIME_CONSTRAINT_POLICY_COUNT;
                boolean_t get_default = FALSE;
                memset(&tcp, 0, sizeof(tcp));
                if (thread_policy_get(tlist[ti], THREAD_TIME_CONSTRAINT_POLICY,
                                      (thread_policy_t)&tcp, &pcnt, &get_default) == KERN_SUCCESS &&
                    !get_default && (tcp.period != 0u || tcp.computation != 0u)) {
                    rt_threads++;
                }
                mach_port_deallocate(mach_task_self(), tlist[ti]);
            }
            vm_deallocate(mach_task_self(), (vm_address_t)tlist,
                          (vm_size_t)tcnt * sizeof(thread_act_t));
        }
        gStats->start_bt_off[4] = total_threads;
        gStats->start_bt_off[5] = rt_threads;
        __atomic_store_n(&gStats->start_bt_count, 6u, __ATOMIC_RELEASE);
    }
    vah_record_start(gStats, client, (int32_t)r, gIoUsers);
    pthread_mutex_unlock(&gLock);
    return r;
}

static OSStatus StopIO(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client)
{
    (void)d;
    if (o != kDevice) return kAudioHardwareBadObjectError;
    pthread_mutex_lock(&gLock);
    if (gIoUsers > 0u && --gIoUsers == 0u) {
        (void)callSelector(ViolinAudioStopOutput);
        if (atomic_exchange_explicit(&gInState, 0u, memory_order_acq_rel) != 0u) {
            (void)callSelector(ViolinAudioStopInput);
        }
    }
    vah_record_stop(gStats, client, gIoUsers);
    pthread_mutex_unlock(&gLock);
    return 0;
}

static OSStatus GetZeroTimeStamp(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client,
                                 Float64 *sampleTime, UInt64 *hostTime, UInt64 *seed)
{
    (void)d; (void)o; (void)client;
    if (!gControl) {
        vah_record_zts(gStats, (int32_t)kAudioHardwareNotRunningError, 0u, 0u, 0u);
        return kAudioHardwareNotRunningError;
    }
    uint32_t seq = 0u;
    uint64_t anchor = 0ULL;
    do {
        seq = gControl->out_seq;
        anchor = gControl->out_anchor_host;
    } while ((seq & 1u) != 0u || seq != gControl->out_seq);

    xring_zero_timestamp_t ts;
    const uint64_t now = mach_absolute_time();
    if (xring_clk_get_zero_timestamp(anchor, gZeroOrigin, kZeroPeriod, gTicksPerFrameQ32,
                                     now, seq, gZeroSeed, &ts) != XRING_CLK_OK) {
        vah_record_zts(gStats, (int32_t)kAudioHardwareNotRunningError, 0u, 0u, now);
        return kAudioHardwareNotRunningError;
    }
    *sampleTime = (Float64)ts.sample_time_frames;
    *hostTime   = ts.host_time_ticks;
    *seed       = ts.seed;
    vah_record_zts(gStats, 0, ts.sample_time_frames, ts.host_time_ticks, now);
    return 0;
}

static OSStatus WillDoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client,
                                  UInt32 op, Boolean *will, Boolean *inPlace)
{
    (void)d; (void)o; (void)client;
    *will = (op == kAudioServerPlugInIOOperationWriteMix || op == kAudioServerPlugInIOOperationReadInput);
    *inPlace = true;
    vah_record_will(gStats, op, *will ? 1 : 0);
    return 0;
}

static OSStatus BeginIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client,
                                 UInt32 op, UInt32 frames, const AudioServerPlugInIOCycleInfo *info)
{
    (void)d; (void)o; (void)client; (void)info;
    vah_record_begin(gStats, op, frames, mach_absolute_time());
    return 0;
}

static OSStatus DoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, AudioObjectID stream,
                              UInt32 client, UInt32 op, UInt32 frames,
                              const AudioServerPlugInIOCycleInfo *info, void *mainBuf, void *secondaryBuf)
{
    (void)d; (void)o; (void)client; (void)secondaryBuf;
    vah_record_do(gStats, op, stream, frames, kOutStream, kInStream, mainBuf ? 0 : 1, info ? 1 : 0,
                  info ? (int64_t)info->mCurrentTime.mSampleTime : 0,
                  info ? (int64_t)info->mOutputTime.mSampleTime : 0,
                  info ? (int64_t)info->mInputTime.mSampleTime : 0);
    if (!gControl || !mainBuf || !info) return 0;

    const uint64_t host = mach_absolute_time();
    const uint64_t anchor = gControl->out_anchor_host;
    const int64_t nowFrames = (host > anchor) ? (int64_t)hostDeltaToFrames(host - anchor) : 0;
    ViolinAudioDiag *diag = (ViolinAudioDiag *)((uint8_t *)gControl + VIOLIN_AUDIO_DIAG_OFFSET);

    if (op == kAudioServerPlugInIOOperationWriteMix && stream == kOutStream) {
        /* Release hardware mic automatically if ReadInput has been idle for > 2.0 s during playback */
        if (atomic_load_explicit(&gInState, memory_order_acquire) == 2u) {
            const uint64_t lastIn = atomic_load_explicit(&gLastReadInputHost, memory_order_relaxed);
            if (lastIn != 0ULL && host > lastIn && hostDeltaToFrames(host - lastIn) > (2u * VIOLIN_AUDIO_RATE)) {
                UInt32 expected = 2u;
                if (atomic_compare_exchange_strong_explicit(&gInState, &expected, 0u,
                                                            memory_order_acq_rel, memory_order_relaxed)) {
                    dispatch_async_f(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), NULL, asyncStopInputWorker);
                }
            }
        }

        static _Thread_local Float32 sPrevGain = -1.0f;
        const int32_t ahead = (int32_t)((int64_t)info->mOutputTime.mSampleTime - nowFrames);
        const int32_t skew  = (int32_t)((int64_t)info->mCurrentTime.mSampleTime - nowFrames);
        if (!diag->writes || skew < diag->skew_min)   diag->skew_min = skew;
        if (!diag->writes || skew > diag->skew_max)   diag->skew_max = skew;
        if (!diag->writes || ahead < diag->ahead_min) diag->ahead_min = ahead;
        if (!diag->writes || ahead > diag->ahead_max) diag->ahead_max = ahead;
        diag->io_frames = frames;
        diag->writes += 1u;

        const Float32 *src = (const Float32 *)mainBuf;
        const uint64_t t0 = (uint64_t)info->mOutputTime.mSampleTime;
        const Float32 targetGain = violin_hal_vol_linear_gain(atomic_load_explicit(&gVolume, memory_order_acquire));
        __atomic_store_n(&gControl->volume_gain_q24,
                         (uint32_t)(targetGain * 16777216.0f),
                         __ATOMIC_RELEASE);

        Float32 peak = 0.0f;
        for (UInt32 i = 0u; i < 2u * frames; ++i) {
            const Float32 v = fabsf(src[i]);
            if (v > peak) peak = v;
        }
        const UInt32 p = (UInt32)(fminf(peak, 1.0f) * 32767.0f);
        if (p > diag->mix_peak) diag->mix_peak = p;

        if (diag->last_host != 0ULL && host > diag->last_host) {
            const uint64_t delta_frames = hostDeltaToFrames(host - diag->last_host);
            const uint64_t ms = (delta_frames * 1000ULL) / VIOLIN_AUDIO_RATE;
            diag->interval[ms < 15u ? 0 : ms < 25u ? 1 : ms < 40u ? 2 : ms < 80u ? 3 : ms < 160u ? 4 : 5] += 1u;
            if (ms < 160u && t0 > diag->last_end) {
                diag->gaps += 1u;
                diag->gap_frames += (uint32_t)(t0 - diag->last_end);
            }
        }
        diag->last_host = host;
        diag->last_end = t0 + frames;
        diag->frames_total += frames;

        const uint64_t written = gControl->out_written;
        if (t0 < written) {
            diag->overlaps += 1u;
            if (written - t0 > diag->overlap_max) diag->overlap_max = (uint32_t)(written - t0);
        }

        violin_hal_v16_mix_write_frames(gOut, VIOLIN_AUDIO_RING_FRAMES, src, t0, frames, targetGain, &sPrevGain);

        const uint64_t t_end = t0 + frames;
        if (t_end > gControl->out_written) gControl->out_written = t_end;
        gControl->out_written_host = host;
    } else if (op == kAudioServerPlugInIOOperationReadInput && stream == kInStream) {
        /* Lazy async mic start on first ReadInput (zero RT thread blocking) */
        atomic_store_explicit(&gLastReadInputHost, host, memory_order_relaxed);
        UInt32 expected = 0u;
        if (atomic_compare_exchange_strong_explicit(&gInState, &expected, 1u,
                                                    memory_order_acq_rel, memory_order_relaxed)) {
            dispatch_async_f(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), NULL, asyncStartInputWorker);
        }

        const int32_t behind = (int32_t)(nowFrames - (int64_t)info->mInputTime.mSampleTime);
        if (!diag->behind_max || behind < diag->behind_min) diag->behind_min = behind;
        if (behind > diag->behind_max) diag->behind_max = behind;
        const Float32 inGain = violin_hal_mic_linear_gain(atomic_load_explicit(&gInVolume, memory_order_acquire));
        uint32_t misses = diag->in_misses;
        (void)violin_hal_mic_read_frames(
            __atomic_load_n(&gControl->state, __ATOMIC_ACQUIRE), ViolinAudioInputReady,
            gIn, VIOLIN_AUDIO_RING_FRAMES,
            gControl->in_written, (uint64_t)info->mInputTime.mSampleTime,
            inGain, (Float32 *)mainBuf, frames, &misses);
        diag->in_misses = misses;
    }
    return 0;
}

static OSStatus EndIOOperation(AudioServerPlugInDriverRef d, AudioObjectID o, UInt32 client,
                               UInt32 op, UInt32 frames, const AudioServerPlugInIOCycleInfo *info)
{
    (void)d; (void)o; (void)client; (void)frames; (void)info;
    vah_record_end(gStats, op);
    return 0;
}

static AudioServerPlugInDriverInterface gInterface = {
    NULL,
    QueryInterface,
    AddRef,
    Release,
    Initialize,
    CreateDevice,
    DestroyDevice,
    AddDeviceClient,
    RemoveDeviceClient,
    PerformDeviceConfigurationChange,
    AbortDeviceConfigurationChange,
    HasProperty,
    IsPropertySettable,
    GetPropertyDataSize,
    GetPropertyData,
    SetPropertyData,
    StartIO,
    StopIO,
    GetZeroTimeStamp,
    WillDoIOOperation,
    BeginIOOperation,
    DoIOOperation,
    EndIOOperation
};

static AudioServerPlugInDriverInterface *gDriver = &gInterface;

static HRESULT QueryInterface(void *self, REFIID uuid, LPVOID *out)
{
    if (!out) return E_NOINTERFACE;
    CFUUIDRef requested = CFUUIDCreateFromUUIDBytes(NULL, uuid);
    HRESULT r = E_NOINTERFACE;
    if (requested && (CFEqual(requested, IUnknownUUID) || CFEqual(requested, kAudioServerPlugInDriverInterfaceUUID))) {
        AddRef(self);
        *out = &gDriver;
        r = S_OK;
    } else {
        *out = NULL;
    }
    if (requested) CFRelease(requested);
    return r;
}

__attribute__((visibility("default")))
void *ViolinAudio_Create(CFAllocatorRef alloc, CFUUIDRef type)
{
    (void)alloc;
    if (!type || !CFEqual(type, kAudioServerPlugInTypeUUID)) {
        return NULL;
    }
    if (gTimebase.denom == 0u) {
        mach_timebase_info(&gTimebase);
        if (gTimebase.numer != 0u) {
            __uint128_t num = ((__uint128_t)1000000000ULL * (__uint128_t)gTimebase.denom) << 32;
            __uint128_t den = (__uint128_t)VIOLIN_AUDIO_RATE * (__uint128_t)gTimebase.numer;
            uint64_t q32 = (uint64_t)xring_clk_u128_div(num, den);
            if (q32 != 0ULL) {
                gTicksPerFrameQ32 = q32;
            }
        }
    }
    AddRef(&gDriver);
    return &gDriver;
}
