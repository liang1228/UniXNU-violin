// SPDX-License-Identifier: MIT
// Native Mali Metal plugin for Xiaomi Pad 7S Pro (violin / XRING O1 / Immortalis-G925 MC16)
// running iPadOS 27.0.1 (24A446).
//
// Reached via standard Apple Metal discovery:
//   IOAcceleratorES (AGXAccelerator) -> MetalPluginName="NativeMaliMetal" ->
//   /System/Library/Extensions/NativeMaliMetal.bundle -> NSPrincipalClass=NativeMaliMetalDevice ->
//   -initWithAcceleratorPort:
//
// Two operating modes controlled by the presence of NativeMaliMetal.publish beside the bundle:
//   - Stage-9C (NativeMaliMetal.publish ABSENT): runs Mali KMD v2 + PanVK v13 + metal2vulkan
//     nmb_selftest + frontendchecks::run on a background worker thread, streams telemetry to
//     [VIOLIN_METAL]/[VIOLIN_METAL2] in ramoops, and returns nil (software UI unchanged).
//   - Stage-9D (NativeMaliMetal.publish PRESENT): publishes native Metal devices backed by
//     metal2vulkan-runtime + Mesa PanVK v13 for backboardd and all client processes, applies
//     the 24A446 BGRA8888 framebuffer patch when fb-bgra=1 is set, and relies on violin's
//     existing 120 Hz zero-tear NativeLegacyDisplay + DPU RCH9 IOSurface presenter.

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <fts.h>
#include <libkern/OSCacheControl.h>
#include <mach/mach.h>
#include <os/log.h>
#include <pthread.h>
#include <pwd.h>
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/ucontext.h>
#include <unistd.h>
#include <string>
#include <vector>
#if __has_feature(ptrauth_calls)
#include <ptrauth.h>
#endif

#include "XringMaliCsfABI.h"
#include "NativeRenderServer.h"
#include "SharedShaderCache.h"
#include "NativeBridgeMetalFrontend.h"
#include "bridge/NativeMetalBridge.h"
#include "bridge/NativeMetalObjects.h"
#include "bridge/FrontendChecks.h"
#include "PrimeShaders.h"

@interface _MTLDevice : NSObject
@end

@interface NativeMaliMetalDeviceBase : NSObject
@end
@implementation NativeMaliMetalDeviceBase
@end

@interface NativeMaliMetalDevice : _MTLDevice
- (id)initWithAcceleratorPort:(unsigned)port;
@end

namespace mali_plugin {

using IOServiceOpenFn = int (*)(unsigned, unsigned, uint32_t, unsigned *);
using IOServiceCloseFn = int (*)(unsigned);
using CallFn = int (*)(unsigned, uint32_t, const void *, size_t, void *, size_t *);
using MapFn = int (*)(unsigned, uint32_t, unsigned, uint64_t *, uint64_t *, uint32_t);
using UnmapFn = int (*)(unsigned, uint32_t, unsigned, uint64_t);

struct MaliLink {
    unsigned port = 0;
    unsigned conn = 0;
    uint32_t tunnelSelector = 0;
    bool useTunnel = false;
    IOServiceOpenFn openFn = nullptr;
    IOServiceCloseFn closeFn = nullptr;
    CallFn call = nullptr;
    MapFn map = nullptr;
    UnmapFn unmap = nullptr;

    void mark(uint32_t value) {
        unsigned c = 0;
        if (openFn && port &&
            openFn(port, mach_task_self(), 0x41470000u | (value & 0xffffu), &c) == 0 &&
            c && closeFn) {
            closeFn(c);
        }
    }

    bool probeTunnel() {
        if (!conn || !call) return false;
        const uint32_t hdr[2] = { XRING_MALI_TUNNEL_MAGIC, XRING_MALI_TUNNEL_PROBE };
        for (uint32_t s = 0; s < 256u; ++s) {
            size_t outSz = 0;
            if (call(conn, s, hdr, sizeof(hdr), nullptr, &outSz) == 0) {
                tunnelSelector = s;
                useTunnel = true;
                return true;
            }
        }
        return false;
    }

    int method(uint32_t sel, const void *inBuf, size_t inLen, void *outBuf, size_t outLen) {
        if (!conn || !call) return -1;
        size_t o = outLen;
        if (useTunnel) {
            uint8_t buf[256];
            if (8u + inLen > sizeof(buf)) return -1;
            const uint32_t hdr[2] = { XRING_MALI_TUNNEL_MAGIC, sel };
            memcpy(buf, hdr, 8u);
            if (inLen && inBuf) memcpy(buf + 8u, inBuf, inLen);
            return call(conn, tunnelSelector, buf, 8u + inLen, outLen ? outBuf : nullptr, outLen ? &o : nullptr);
        }
        return call(conn, sel, inBuf, inLen, outLen ? outBuf : nullptr, outLen ? &o : nullptr);
    }
};

static MaliLink *makeLink(unsigned port) {
    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL);
    if (!iokit) return nullptr;
    MaliLink *link = new MaliLink;
    link->port = port;
    link->openFn = (IOServiceOpenFn)dlsym(iokit, "IOServiceOpen");
    link->closeFn = (IOServiceCloseFn)dlsym(iokit, "IOServiceClose");
    link->call = (CallFn)dlsym(iokit, "IOConnectCallStructMethod");
    link->map = (MapFn)dlsym(iokit, "IOConnectMapMemory64");
    link->unmap = (UnmapFn)dlsym(iokit, "IOConnectUnmapMemory64");
    return link;
}

#ifdef NATIVE_BRIDGE_METAL_SCANOUT_FENCE
static MaliLink *gScanoutLink;

static int beginScanoutWrite(uint64_t command, const uint64_t *aliases, size_t count) {
    std::vector<uint64_t> args(2 + count);
    const XringMaliAbiScanoutWriteBegin header = {command, static_cast<uint32_t>(count), 0};
    memcpy(args.data(), &header, sizeof(header));
    memcpy(args.data() + 2, aliases, count * sizeof(*aliases));
    const int result = gScanoutLink->method(XRING_MALI_METHOD_SCANOUT_WRITE_BEGIN, args.data(),
                                           args.size() * sizeof(args[0]), nullptr, 0);
    if (result)
        os_log_error(OS_LOG_DEFAULT, "[FENCE] begin command=%{public}llu error=%{public}x",
                     static_cast<unsigned long long>(command), result);
    return result;
}

static void endScanoutWrite(uint64_t command, bool completed) {
    const XringMaliAbiScanoutWriteEnd args = {command, completed ? 4u : 5u, 0};
    const int result = gScanoutLink->method(XRING_MALI_METHOD_SCANOUT_WRITE_END, &args,
                                           sizeof(args), nullptr, 0);
    if (result)
        os_log_error(OS_LOG_DEFAULT, "[FENCE] end command=%{public}llu error=%{public}x",
                     static_cast<unsigned long long>(command), result);
}
#endif

static void streamTextWithStart(MaliLink &link, uint32_t startMark, const char *text) {
    if (!text) text = "";
    /* Match XringMaliCsf.cpp:3914-3931: 0x7FFF selects report2, 0x7FFE selects report;
     * 0x7000 | byte appends one ASCII byte; trailing 0x7FFE flushes [VIOLIN_METAL_MSG]. */
    link.mark(startMark);
    const size_t len = strlen(text);
    for (size_t i = 0; i < len && i < 63; ++i) {
        const unsigned ch = (unsigned char)text[i];
        if (ch >= 0x20u && ch < 0x7fu) link.mark(0x7000u | ch);
    }
    link.mark(0x7ffeu);
}

static void streamText(MaliLink &link, const char *text) {
    streamTextWithStart(link, 0x7ffeu, text);
}

static void streamText2(MaliLink &link, const char *text) {
    streamTextWithStart(link, 0x7fffu, text);
}

static bool bundleSiblingPath(const char *name, char *out, size_t size) {
    Dl_info info = {};
    if (!dladdr(reinterpret_cast<const void *>(&bundleSiblingPath), &info) || !info.dli_fname)
        return false;
    snprintf(out, size, "%s", info.dli_fname);
    char *bundle = strstr(out, "/NativeMaliMetal.bundle/");
    if (!bundle) return false;
    snprintf(bundle + 1, size - size_t(bundle + 1 - out), "%s", name);
    return access(out, R_OK) == 0;
}

static bool panvkLibraryPath(char *out, size_t size) {
    Dl_info info = {};
    if (!dladdr(reinterpret_cast<const void *>(&panvkLibraryPath), &info) || !info.dli_fname)
        return false;
    snprintf(out, size, "%s", info.dli_fname);
    char *slash = strrchr(out, '/');
    if (!slash) return false;
    snprintf(slash + 1, size - size_t(slash + 1 - out), "libvulkan_panfrost.dylib");
    return true;
}

static const char *bootArgToken(const char *args, const char *prefix) {
    const size_t len = strlen(prefix);
    for (const char *at = args; (at = strstr(at, prefix)); at += len) {
        if (at == args || at[-1] == ' ') return at;
    }
    return nullptr;
}

static bool bootArgSet(const char *key) {
    char args[1100] = {};
    size_t sz = sizeof(args) - 1;
    if (sysctlbyname("kern.bootargs", args, &sz, nullptr, 0) != 0) return false;
    const char *at = bootArgToken(args, key);
    const size_t len = strlen(key);
    return at && (at[len] == 0 || at[len] == ' ');
}

static bool publishRequested() {
    // A warm Data volume can retain the publish marker from a Stage-9D boot.
    if (bootArgSet("mali-smoke=1")) return false;
    char path[1024];
    return bundleSiblingPath("NativeMaliMetal.publish", path, sizeof(path));
}

static bool readTask(uintptr_t addr, void *out, size_t sz) {
    vm_size_t got = 0;
    return vm_read_overwrite(mach_task_self(), addr, sz, (vm_address_t)out, &got) == KERN_SUCCESS && got == sz;
}

static bool writeTask(uintptr_t addr, const void *data, size_t sz) {
    return vm_write(mach_task_self(), addr, (vm_offset_t)data, (mach_msg_type_number_t)sz) == KERN_SUCCESS;
}

// iPadOS 27.0.1 (24A446) QuartzCore IOMFBDisplay::framebuffer_pixel_format patch (fb-bgra=1):
// NOPs `tbnz w8, #0` (0x37000608) at 0x184461928 + slide so backboardd renders 8-bit BGRA8888
// directly into the 120 Hz DPU RCH9 scanout surface instead of 64-bit RGhA half-float.
static unsigned patchFramebufferBranch(uintptr_t site) {
    uint32_t word = 0;
    if (!readTask(site, &word, sizeof(word))) return 0x6E40;
    if (word == 0xd503201f) return 0x6E42;
    if (word != 0x37000608) return 0x6E41;
    const vm_address_t page = site & ~(uintptr_t)(vm_page_size - 1);
    if (vm_protect(mach_task_self(), page, vm_page_size, FALSE,
                   VM_PROT_READ | VM_PROT_WRITE | VM_PROT_COPY) != KERN_SUCCESS)
        return 0x6E51;
    const uint32_t nop = 0xd503201f;
    const bool wrote = vm_write(mach_task_self(), site, (vm_offset_t)&nop, sizeof(nop)) == KERN_SUCCESS;
    const bool restored = vm_protect(mach_task_self(), page, vm_page_size, FALSE,
                                     VM_PROT_READ | VM_PROT_EXECUTE) == KERN_SUCCESS;
    sys_icache_invalidate((void *)site, sizeof(nop));
    if (!wrote) return 0x6E52;
    if (!restored) return 0x6E53;
    return 0x6E42;
}

static void *streamTelemetry(void *arg) {
    MaliLink *link = static_cast<MaliLink *>(arg);
    pthread_setname_np("native-mali-telemetry");
    pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0);
    sleep(5);
    static char table[8192], sent[48][92];
    for (unsigned pass = 0;; ++pass) {
        native_bridge_metal_telemetry(table, sizeof(table));
        unsigned row = 0;
        for (char *line = table; *line; ++row) {
            char *end = strchr(line, '\n');
            if (end) *end = 0;
            if (pass % 5 == 0) os_log(OS_LOG_DEFAULT, "NativeMaliMetal table: %{public}s", line);
            if (row < 48 && strncmp(sent[row], line, sizeof(sent[row]) - 1)) {
                strlcpy(sent[row], line, sizeof(sent[row]));
                link->mark(0xC000u | row);
                const size_t length = strlen(sent[row]);
                for (size_t i = 0; i < length; i += 2) {
                    const unsigned a = (unsigned char)sent[row][i] & 0x7fu;
                    const unsigned b = i + 1 < length ? ((unsigned char)sent[row][i + 1] & 0x7fu) : 0u;
                    link->mark(0x8000u | (a << 7) | b);
                }
            }
            if (!end) { ++row; break; }
            line = end + 1;
        }
        for (; row < 48; ++row) {
            if (sent[row][0]) { sent[row][0] = 0; link->mark(0xC000u | row); }
        }
        sleep(6);
    }
    return nullptr;
}

// ---------------- Stage-9C unpublished smoke worker (KMD v2 + PanVK v13 + Metal bridge) ----------------

struct SmokeJob {
    MaliLink *link;
    char panvk[1024];
    char cache[512];
    NmbSelftest result;
    uint32_t code;
    frontendchecks::Report frontend;
    bool frontendRan;
    bool frontendOpened;
    char missing[64];
    char error[48];
    char crashText[64];
    bool crashed;
    volatile uint32_t last;
    volatile bool done;
};

static SmokeJob *gSmokeJob = nullptr;
static pthread_t gSmokeThread;
static volatile bool gSmokeGuardActive = false;
static sigjmp_buf gSmokeJmpBuf;
static const int gGuardedSigs[4] = { SIGILL, SIGSEGV, SIGBUS, SIGTRAP };
static struct sigaction gPrevSigActs[4];
static volatile int gCrashSig = 0;
static volatile int gCrashCode = 0;
static volatile uintptr_t gCrashPc = 0;
static volatile uintptr_t gCrashLr = 0;
static volatile uintptr_t gCrashAddr = 0;
static volatile uint32_t gCrashInsn = 0;

static void smokeSignalHandler(int sig, siginfo_t *info, void *uctx) {
    if (!gSmokeGuardActive || !pthread_equal(pthread_self(), gSmokeThread)) {
        for (int i = 0; i < 4; ++i) {
            if (gGuardedSigs[i] == sig) {
                sigaction(sig, &gPrevSigActs[i], nullptr);
                if (gPrevSigActs[i].sa_flags & SA_SIGINFO) {
                    if (gPrevSigActs[i].sa_sigaction) {
                        gPrevSigActs[i].sa_sigaction(sig, info, uctx);
                        return;
                    }
                } else if (gPrevSigActs[i].sa_handler != SIG_DFL && gPrevSigActs[i].sa_handler != SIG_IGN) {
                    gPrevSigActs[i].sa_handler(sig);
                    return;
                }
                break;
            }
        }
        raise(sig);
        return;
    }
    gSmokeGuardActive = false;
    gCrashSig = sig;
    gCrashCode = info ? info->si_code : 0;
    gCrashAddr = info ? reinterpret_cast<uintptr_t>(info->si_addr) : 0;
    uintptr_t pc = 0, lr = 0;
    if (uctx) {
        ucontext_t *uc = static_cast<ucontext_t *>(uctx);
        if (uc->uc_mcontext) {
#if defined(__DARWIN_OPAQUE_ARM_THREAD_STATE64) && __DARWIN_OPAQUE_ARM_THREAD_STATE64
            pc = static_cast<uintptr_t>(__darwin_arm_thread_state64_get_pc(uc->uc_mcontext->__ss));
            lr = static_cast<uintptr_t>(__darwin_arm_thread_state64_get_lr(uc->uc_mcontext->__ss));
#else
            pc = static_cast<uintptr_t>(uc->uc_mcontext->__ss.__pc);
            lr = static_cast<uintptr_t>(uc->uc_mcontext->__ss.__lr);
#endif
        }
    }
    gCrashPc = pc;
    gCrashLr = lr;
    uint32_t insn = 0;
    if ((sig == SIGILL || sig == SIGTRAP) && pc && (pc & 3u) == 0) {
        readTask(pc, &insn, sizeof(insn));
    }
    gCrashInsn = insn;
    siglongjmp(gSmokeJmpBuf, sig ? sig : 1);
}

static void smokeMark(uint32_t val) {
    if (gSmokeJob) {
        gSmokeJob->last = val;
        if (gSmokeJob->link) gSmokeJob->link->mark(val);
    }
}

static void smokeMissing(const char *cls, const char *sel) {
    if (gSmokeJob && !gSmokeJob->missing[0]) {
        snprintf(gSmokeJob->missing, sizeof(gSmokeJob->missing), "FM %.20s %.36s", cls, sel);
    }
}

static void runKmdQuickSmoke(MaliLink &link, const char *proc) {
    char line[64];
    int kr = link.openFn ? link.openFn(link.port, mach_task_self(), XRING_MALI_PLUGIN_OPEN_TYPE, &link.conn) : -1;
    if (kr != 0 || !link.conn) {
        snprintf(line, sizeof(line), "%.10s KMD open err=%x", proc, (unsigned)kr);
        streamText(link, line);
        return;
    }
    bool tun = link.probeTunnel();
    XringMaliAbiDeviceInfo info = {};
    kr = link.method(XRING_MALI_METHOD_QUERY_DEVICE_INFO, nullptr, 0, &info, sizeof(info));
    if (kr != 0 || info.abi_version != XRING_MALI_ABI_VERSION) {
        snprintf(line, sizeof(line), "%.10s KMD info err=%x v%u t%u", proc, (unsigned)kr, info.abi_version, (unsigned)tun);
        streamText(link, line);
        link.closeFn(link.conn);
        link.conn = 0;
        return;
    }
    XringMaliAbiBoAlloc areq = { 4096, XRING_MALI_BO_FLAG_WRITE_COMBINE, 12 };
    XringMaliAbiBoAllocReply arep = {};
    int bkr = link.method(XRING_MALI_METHOD_BO_ALLOC, &areq, sizeof(areq), &arep, sizeof(arep));
    int mkr = -1;
    uint32_t rd = 0;
    if (bkr == 0 && arep.handle) {
        XringMaliAbiBoCpuMap cmreq = { arep.handle };
        XringMaliAbiBoCpuMapReply cmrep = {};
        if (link.method(XRING_MALI_METHOD_BO_CPU_MAP, &cmreq, sizeof(cmreq), &cmrep, sizeof(cmrep)) == 0 && cmrep.token) {
            uint64_t addr = 0, sz = 0;
            mkr = link.map(link.conn, cmrep.token, mach_task_self(), &addr, &sz, 0x401u);
            if (mkr == 0 && addr) {
                volatile uint32_t *p = reinterpret_cast<volatile uint32_t *>(addr);
                p[0] = 0x5A9C1301u;
                rd = p[0];
                link.unmap(link.conn, cmrep.token, mach_task_self(), addr);
            }
            XringMaliAbiBoCpuUnmap ureq = { arep.handle, cmrep.token, 0 };
            link.method(XRING_MALI_METHOD_BO_CPU_UNMAP, &ureq, sizeof(ureq), nullptr, 0);
        }
        XringMaliAbiBoFree freq = { arep.handle };
        link.method(XRING_MALI_METHOD_BO_FREE, &freq, sizeof(freq), nullptr, 0);
    }
    snprintf(line, sizeof(line), "%.8s KMD ok id=%x s%u tun=%u rd=%x",
             proc, info.gpu_id, link.tunnelSelector, (unsigned)tun, rd);
    streamText(link, line);
    link.closeFn(link.conn);
    link.conn = 0;
}

static void *smokeWorker(void *arg) {
    SmokeJob *job = static_cast<SmokeJob *>(arg);
    const uint8_t *qc = nullptr;
    size_t qcBytes = 0;
    const int fd = open("/System/Library/Frameworks/QuartzCore.framework/default.metallib", O_RDONLY);
    struct stat st = {};
    if (fd >= 0 && fstat(fd, &st) == 0 && st.st_size > 0) {
        void *m = mmap(nullptr, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
        if (m != MAP_FAILED) { qc = static_cast<const uint8_t *>(m); qcBytes = (size_t)st.st_size; }
    }
    if (fd >= 0) close(fd);

    gSmokeThread = pthread_self();
    gCrashSig = 0;
    gCrashCode = 0;
    gCrashPc = 0;
    gCrashLr = 0;
    gCrashAddr = 0;
    gCrashInsn = 0;
    struct sigaction sa = {};
    sa.sa_sigaction = smokeSignalHandler;
    sa.sa_flags = SA_SIGINFO | SA_NODEFER;
    sigemptyset(&sa.sa_mask);
    for (int i = 0; i < 4; ++i) {
        sigaction(gGuardedSigs[i], &sa, &gPrevSigActs[i]);
    }

    if (sigsetjmp(gSmokeJmpBuf, 1) == 0) {
        gSmokeGuardActive = true;
        job->code = nmb_selftest(job->panvk, job->cache, qc, qcBytes, smokeMark, &job->result);
        if (job->code == 0) {
            smokeMark(0x6600);
            id device = native_bridge_metal_open(job->panvk, job->cache, 0, smokeMissing);
            if (!device) {
                strlcpy(job->error, nmb_last_error(), sizeof(job->error));
            } else {
                job->frontendOpened = true;
                size_t bytes = 0;
                const void *air = nmb_fixture_air(&bytes);
                id library = native_bridge_metal_library_with_air(air, bytes);
                air = nmb_function_constant_air(&bytes);
                id fcLibrary = native_bridge_metal_library_with_air(air, bytes);
                if (!library || !fcLibrary) {
                    strlcpy(job->error, nmb_last_error(), sizeof(job->error));
                } else {
                    job->frontend.mark = smokeMark;
                    job->frontendRan = true;
                    @try {
                        frontendchecks::run(device, library, fcLibrary, nil, &job->frontend);
                    } @catch (NSException *ex) {
                        ++job->frontend.failed;
                        snprintf(job->frontend.first, sizeof(job->frontend.first), "exc %.40s",
                                 ex.name.UTF8String ?: "?");
                    }
                }
            }
        }
        gSmokeGuardActive = false;
    } else {
        gSmokeGuardActive = false;
        job->crashed = true;
        job->code = 0xdead0000u | static_cast<uint32_t>(gCrashSig & 0xff);
        Dl_info dli = {};
        const char *img = "?";
        uintptr_t off = gCrashPc;
        if (gCrashPc && dladdr(reinterpret_cast<const void *>(gCrashPc), &dli) && dli.dli_fname) {
            const char *slash = strrchr(dli.dli_fname, '/');
            img = slash ? slash + 1 : dli.dli_fname;
            off = gCrashPc - reinterpret_cast<uintptr_t>(dli.dli_fbase);
        }
        uintptr_t lrOff = gCrashLr;
        Dl_info lri = {};
        if (gCrashLr && dladdr(reinterpret_cast<const void *>(gCrashLr), &lri) && lri.dli_fbase) {
            lrOff = gCrashLr - reinterpret_cast<uintptr_t>(lri.dli_fbase);
        }
        if (gCrashSig == SIGILL || gCrashSig == SIGTRAP) {
            snprintf(job->crashText, sizeof(job->crashText), "CRASH s%d %.12s+%lx lr+%lx i=%08x",
                     gCrashSig, img, (unsigned long)off, (unsigned long)lrOff, gCrashInsn);
        } else {
            snprintf(job->crashText, sizeof(job->crashText), "CRASH s%d %.12s+%lx lr+%lx a=%lx",
                     gCrashSig, img, (unsigned long)off, (unsigned long)lrOff, (unsigned long)gCrashAddr);
        }
    }

    for (int i = 0; i < 4; ++i) {
        sigaction(gGuardedSigs[i], &gPrevSigActs[i], nullptr);
    }
    if (qc) munmap(const_cast<uint8_t *>(qc), qcBytes);

    __atomic_store_n(&job->done, true, __ATOMIC_RELEASE);
    return nullptr;
}

static void runStage9cSmoke(unsigned port, const char *proc) {
    MaliLink *link = makeLink(port);
    if (!link) return;
    link->mark(0x6500);
    runKmdQuickSmoke(*link, proc);

    char panvk[1024];
    if (!panvkLibraryPath(panvk, sizeof(panvk))) {
        streamText2(*link, "M no libvulkan_panfrost.dylib");
        link->mark(0x65f1);
        return;
    }

    SmokeJob *job = new SmokeJob{};
    job->link = link;
    strlcpy(job->panvk, panvk, sizeof(job->panvk));
    if (!confstr(_CS_DARWIN_USER_CACHE_DIR, job->cache, sizeof(job->cache) - 16))
        strlcpy(job->cache, "/tmp/", sizeof(job->cache));
    strlcat(job->cache, "m2v", sizeof(job->cache));
    mkdir(job->cache, 0700);
    if (access(job->cache, W_OK) != 0) setenv("METAL2VULKAN_SHADER_CACHE_OPTIONAL", "1", 1);

    gSmokeJob = job;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setstacksize(&attr, 8u << 20);
    pthread_t th;
    if (pthread_create(&th, &attr, smokeWorker, job) != 0) {
        pthread_attr_destroy(&attr);
        link->mark(0x65fd);
        gSmokeJob = nullptr;
        delete job;
        return;
    }
    pthread_attr_destroy(&attr);

    static const unsigned checkpoints[] = { 30, 90, 150 };
    unsigned next = 0;
    for (unsigned tenths = 0; !__atomic_load_n(&job->done, __ATOMIC_ACQUIRE); ++tenths) {
        usleep(100000);
        if (next < 3 && tenths == checkpoints[next] * 10) {
            char txt[64];
            snprintf(txt, sizeof(txt), "MW %x %us", job->last, checkpoints[next]);
            streamText2(*link, txt);
            ++next;
        }
    }
    pthread_join(th, nullptr);

    if (job->crashed) {
        streamText2(*link, job->crashText);
        link->mark(0x65fc);
        gSmokeJob = nullptr;
        delete job;
        return;
    }

    const NmbSelftest &r = job->result;
    char text[64];
    int at = snprintf(text, sizeof(text), "M s%x c%u r%u i%u q%u k%u/%u p%u/%u",
                      r.stage, r.compute_bad, r.render_bad, r.import_bad,
                      r.qc_functions, r.qc_kernels_ok, r.qc_kernels_failed,
                      r.qc_pairs_ok, r.qc_pairs_failed);
    char *rest = text + (at > 0 && at < (int)sizeof(text) ? at : 0);
    size_t room = sizeof(text) - size_t(rest - text);
    if (job->code) snprintf(rest, room, " %s", r.message);
    else if (!job->frontendOpened) snprintf(rest, room, " Fo %s", job->error);
    else if (!job->frontendRan) snprintf(rest, room, " Fx %s", job->error);
    else if (job->frontend.failed) snprintf(rest, room, " F%u %s", job->frontend.failed, job->frontend.first);
    else snprintf(rest, room, " F0%s%s", job->missing[0] ? " " : "", job->missing[0] ? job->missing + 3 : "");

    streamText2(*link, text);
    if (job->code && r.message[0]) {
        const char *detail = strstr(r.message, "contract: ");
        detail = detail ? (detail + 10) : r.message;
        size_t dlen = strlen(detail);
        for (size_t off = 0; off < dlen && off < 180; off += 58) {
            char chunk[64];
            snprintf(chunk, sizeof(chunk), "E%u %.58s", (unsigned)(off / 58), detail + off);
            streamText(*link, chunk);
        }
    }
    const bool ok = !job->code && !r.compute_bad && !r.render_bad && !r.import_bad;
    link->mark(ok ? 0x65f0 : 0x65f1);
    if (!job->code) link->mark(job->frontendRan && !job->frontend.failed ? 0x66f0 : 0x66f1);
    gSmokeJob = nullptr;
    delete job;
}

// ---------------- Stage-9D published mode (backboardd + all client processes) ----------------

static unsigned gClientPort = 0;

static void clientFailure(unsigned port, const char *step, const char *detail) {
    if (MaliLink *link = makeLink(port)) {
        if (!detail) detail = "";
        if (!strncmp(detail, "native-metal: ", 14)) detail += 14;
        char shown[48];
        const size_t len = strlen(detail);
        if (len <= 46) strlcpy(shown, detail, sizeof(shown));
        else snprintf(shown, sizeof(shown), "%.18s~%s", detail, detail + len - 27);
        char text[64];
        snprintf(text, sizeof(text), "%.14s %s", step, shown);
        streamText(*link, text);
    }
}

static id clientDevice(unsigned port) {
    char panvk[1024];
    if (!panvkLibraryPath(panvk, sizeof(panvk))) {
        clientFailure(port, "no-panvk", "");
        return nil;
    }
    uint64_t registryID = 0;
    if (void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL)) {
        if (auto retain = (int (*)(unsigned))dlsym(iokit, "IOObjectRetain")) retain(port);
        if (auto entryID = (int (*)(unsigned, uint64_t *))dlsym(iokit, "IORegistryEntryGetRegistryEntryID"))
            entryID(port, &registryID);
    }
    CFPreferencesSetAppValue(CFSTR("CAEnableIOSurfaceCompression"), kCFBooleanFalse, kCFPreferencesCurrentApplication);

    char candidates[3][512] = {};
    if (!confstr(_CS_DARWIN_USER_CACHE_DIR, candidates[0], sizeof(candidates[0]) - 24)) candidates[0][0] = 0;
    if (!confstr(_CS_DARWIN_USER_TEMP_DIR, candidates[1], sizeof(candidates[1]) - 24)) candidates[1][0] = 0;
    strlcpy(candidates[2], sharedShaderCacheDirectory().c_str(), sizeof(candidates[2]));

    id device = nil;
    const char *lastError = "";
    unsigned usable = 0;
    for (unsigned i : { 2u, 0u, 1u }) {
        if (device) break;
        if (!candidates[i][0]) continue;
        if (i == 0) {
            strlcat(candidates[i], "com.apple.metal", sizeof(candidates[i]));
            mkdir(candidates[i], 0700);
            strlcat(candidates[i], "/", sizeof(candidates[i]));
        }
        if (i != 2) strlcat(candidates[i], "m2v", sizeof(candidates[i]));
        mkdir(candidates[i], 0700);
        if (access(candidates[i], W_OK) != 0) continue;
        ++usable;
        @try {
            device = native_bridge_metal_open(panvk, candidates[i], registryID, nullptr);
        } @catch (NSException *) {
            device = nil;
            lastError = "exception";
        }
        if (!device && !lastError[0]) lastError = nmb_last_error();
    }
    if (!device && !usable) {
        setenv("METAL2VULKAN_SHADER_CACHE_OPTIONAL", "1", 1);
        const char *path = candidates[0][0] ? candidates[0] : candidates[1][0] ? candidates[1] : "/var/mobile/tmp/m2v";
        @try {
            device = native_bridge_metal_open(panvk, path, registryID, nullptr);
        } @catch (NSException *) {
            device = nil;
            lastError = "exception";
        }
        if (!device && !lastError[0]) lastError = nmb_last_error();
    }
    if (!device) {
        clientFailure(port, usable ? "no-device" : "no-cachedir", lastError);
    } else {
        gClientPort = port;
        native_bridge_metal_problem_hook = [](const char *problem) {
            clientFailure(gClientPort, "problem", problem);
        };
    }
    return device;
}

static id publishDeviceForPort(unsigned port) {
    @synchronized([NativeMaliMetalDeviceBase class]) {
        static id device = nil;
        if (device) return device;

        if (bootArgSet("diag=1")) setenv("SHENG_DIAG", "1", 1);
        if (!nativeIsRenderServer()) {
            device = clientDevice(port);
            return device;
        }

        if (void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL)) {
            if (auto retain = (int (*)(unsigned))dlsym(iokit, "IOObjectRetain")) retain(port);
        }
        MaliLink *link = makeLink(port);
        if (!link) return nil;
        link->mark(0x6800);

#ifdef NATIVE_BRIDGE_METAL_SCANOUT_FENCE
        if (strcmp(getprogname(), "backboardd") == 0) {
            const int result = link->openFn(port, mach_task_self(), XRING_MALI_PLUGIN_OPEN_TYPE, &link->conn);
            if (result != 0) {
                os_log_error(OS_LOG_DEFAULT, "[FENCE] open error=%{public}x", result);
                return nil;
            }
            gScanoutLink = link;
            native_bridge_metal_scanout_end = endScanoutWrite;
            native_bridge_metal_scanout_begin = beginScanoutWrite;
        }
#endif

        char panvk[1024];
        if (!panvkLibraryPath(panvk, sizeof(panvk))) {
            link->mark(0x68f1);
            return nil;
        }
        link->mark(0x6801);

        uint64_t registryID = 0;
        if (void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL)) {
            if (auto entryID = (int (*)(unsigned, uint64_t *))dlsym(iokit, "IORegistryEntryGetRegistryEntryID"))
                entryID(port, &registryID);
        }

        // Plain 8-bit BGRA8888 uncompressed framebuffers for violin's 120 Hz DPU RCH9 presenter
        setenv("CA_DISABLE_FRAMEBUFFER_COMPRESSION", "1", 1);
        setenv("CA_DISPLAY_EDR_HEADROOM", "1", 1);
        setenv("CA_FP16_MIN_HEADROOM", "1e30", 1);
        setenv("CA_ALLOW_EDR_MIRRORING", "0", 1);
        uint32_t fbMark = 0;
#if defined(__arm64e__)
        if (void *start = dlsym(RTLD_DEFAULT, "CARenderServerStart")) {
            const uintptr_t slide = (uintptr_t)ptrauth_strip(start, ptrauth_key_function_pointer) - 0x1846dce88;
            const float one = 1.0f, never = 1e30f;
            const uint8_t off = 0;
            link->mark(writeTask(0x1e7021014 + slide, &one, sizeof(one)) ? 0x6E01 : 0x6EF1);
            link->mark(writeTask(0x1e7021104 + slide, &never, sizeof(never)) ? 0x6E02 : 0x6EF2);
            link->mark(writeTask(0x1e702116c + 156 + slide, &off, sizeof(off)) ? 0x6E03 : 0x6EF3);
            if (!strcmp(getprogname(), "backboardd") && bootArgSet("fb-bgra=1")) {
                fbMark = patchFramebufferBranch(0x184461928 + slide);
                link->mark(fbMark);
            }
        }
#endif
        unsetenv("METAL2VULKAN_LOG_PIPELINES");
        CFPreferencesSetAppValue(CFSTR("CAEnableFramebufferCompression"), kCFBooleanFalse, kCFPreferencesCurrentApplication);
        CFPreferencesSetAppValue(CFSTR("CAEnableIOSurfaceCompression"), kCFBooleanFalse, kCFPreferencesCurrentApplication);

        char candidates[6][512] = {};
        if (!confstr(_CS_DARWIN_USER_CACHE_DIR, candidates[0], sizeof(candidates[0]) - 24)) candidates[0][0] = 0;
        if (!confstr(_CS_DARWIN_USER_TEMP_DIR, candidates[1], sizeof(candidates[1]) - 24)) candidates[1][0] = 0;
        strlcpy(candidates[2], "/tmp/", sizeof(candidates[2]));
        strlcpy(candidates[3], "/private/var/tmp/", sizeof(candidates[3]));
        if (const passwd *user = getpwuid(getuid()); user && user->pw_dir && user->pw_dir[0]) {
            snprintf(candidates[4], sizeof(candidates[4]) - 24, "%s/Library/Caches/com.apple." NATIVE_RENDER_SERVER, user->pw_dir);
            mkdir(candidates[4], 0700);
            strlcat(candidates[4], "/", sizeof(candidates[4]));
        }
        strlcpy(candidates[5], sharedShaderCacheDirectory().c_str(), sizeof(candidates[5]));

        std::string chosenCache;
        for (unsigned i : { 5u, 4u, 0u, 1u, 2u, 3u }) {
            if (device) break;
            if (!candidates[i][0]) continue;
            if (i == 0) {
                strlcat(candidates[i], "com.apple.metal", sizeof(candidates[i]));
                mkdir(candidates[i], 0700);
                strlcat(candidates[i], "/", sizeof(candidates[i]));
            }
            if (i < 5) strlcat(candidates[i], "m2v", sizeof(candidates[i]));
            mkdir(candidates[i], 0700);
            if (access(candidates[i], W_OK) != 0) continue;
            @try {
                device = native_bridge_metal_open(panvk, candidates[i], registryID, nullptr);
            } @catch (NSException *) {
                device = nil;
            }
            if (device) {
                link->mark(0x6810u + i);
                chosenCache = candidates[i];
            }
        }
        if (!device) {
            setenv("METAL2VULKAN_SHADER_CACHE_OPTIONAL", "1", 1);
            @try {
                device = native_bridge_metal_open(panvk, "/tmp/m2v", registryID, nullptr);
            } @catch (NSException *) {
                device = nil;
            }
        }
        if (!device) {
            link->mark(0x68f2);
            char txt[64];
            snprintf(txt, sizeof(txt), "PUB no device: %.40s", nmb_last_error());
            streamText(*link, txt);
            return nil;
        }

        link->mark(0x6802);
        pthread_attr_t attr;
        pthread_attr_init(&attr);
        pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
        pthread_attr_setstacksize(&attr, 1u << 20);
        if (getenv("SHENG_DIAG")) {
            pthread_t telemetry;
            pthread_create(&telemetry, &attr, streamTelemetry, link);
        }
        if (!chosenCache.empty() && !bootArgSet("gpu-prime=0")) {
            pthread_attr_setstacksize(&attr, 8u << 20);
            static std::string gPrimeCache;
            gPrimeCache = chosenCache;
            pthread_t primer;
            pthread_create(&primer, &attr, [](void *) -> void * {
                pthread_setname_np("native-mali-prime");
                prime::run((id<MTLDevice>)device, gPrimeCache, 90, std::string(), false);
                return nullptr;
            }, nullptr);
        }
        pthread_attr_destroy(&attr);
        {
            char pubMsg[64];
            snprintf(pubMsg, sizeof(pubMsg), "PUB ok fb=%x mk=6803", fbMark);
            streamText(*link, pubMsg);
        }
        link->mark(0x6803);
        return device;
    }
}

}  // namespace mali_plugin

@implementation NativeMaliMetalDevice
- (id)initWithAcceleratorPort:(unsigned)port {
    self = [super init];
    if (!self || !port) return nil;
    if (mali_plugin::publishRequested()) {
        return mali_plugin::publishDeviceForPort(port);
    }

    // Stage-9C unpublished smoke: run only in backboardd to avoid concurrent duplicate GPU selftests
    if (strcmp(getprogname(), "backboardd") != 0) {
        return nil;
    }

    static bool attempted = false;
    if (attempted) return nil;
    attempted = true;

    if (void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL)) {
        if (auto retain = (int (*)(unsigned))dlsym(iokit, "IOObjectRetain")) retain(port);
    }
    struct Job { unsigned port; char name[32]; };
    Job *job = new Job{ port, {} };
    strlcpy(job->name, getprogname(), sizeof(job->name));

    pthread_t th;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&th, &attr, [](void *arg) -> void * {
            Job *j = static_cast<Job *>(arg);
            unsigned p = j->port;
            if (void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW | RTLD_LOCAL)) {
                auto matching = (void *(*)(const char *))dlsym(iokit, "IOServiceMatching");
                auto getSvc = (unsigned (*)(unsigned, void *))dlsym(iokit, "IOServiceGetMatchingService");
                if (matching && getSvc) {
                    unsigned own = getSvc(0, matching("IOAcceleratorES"));
                    if (own) p = own;
                }
            }
            mali_plugin::runStage9cSmoke(p, j->name);
            delete j;
            return nullptr;
        }, job) != 0) {
        delete job;
    }
    pthread_attr_destroy(&attr);
    return nil;
}
@end
