/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * violin_apfs_grow.c — Online lossless APFS container grow utility for iPadOS 27 (24A446).
 *
 * Calls AppleAPFSUserClient externalMethod Selector 2 (containerResize, verified in 24A446
 * com.apple.filesystems.apfs @ 0xfffffe000aae8590) with newSizeBytes=0 (auto-query full
 * parent IOMedia size, e.g., 112 GiB SHNGDATA v2).
 *
 * Usage:
 *   violin-apfs-grow [--check | --grow] [--uuid <container-uuid>]
 *
 * Default Data container UUID: 52A098A8-095B-4C4E-9BEB-0BB6FA9D873F
 * Zero PrivateFrameworks linked (dynamically resolves public IOKit symbols via dlopen).
 */
#include <CoreFoundation/CoreFoundation.h>
#include <dlfcn.h>
#include <inttypes.h>
#include <mach/mach.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <unistd.h>

#define DEFAULT_DATA_CONTAINER_UUID "52A098A8-095B-4C4E-9BEB-0BB6FA9D873F"
#define APFS_UC_SELECTOR_CONTAINER_RESIZE 2u

typedef mach_port_t io_object_t;
typedef io_object_t io_service_t;
typedef io_object_t io_iterator_t;
typedef io_object_t io_registry_entry_t;
typedef io_object_t io_connect_t;

typedef CFMutableDictionaryRef (*fn_IOServiceMatching)(const char *);
typedef kern_return_t (*fn_IOServiceGetMatchingServices)(mach_port_t, CFDictionaryRef, io_iterator_t *);
typedef io_object_t (*fn_IOIteratorNext)(io_iterator_t);
typedef kern_return_t (*fn_IOObjectRelease)(io_object_t);
typedef CFTypeRef (*fn_IORegistryEntryCreateCFProperty)(io_registry_entry_t, CFStringRef, CFAllocatorRef, uint32_t);
typedef kern_return_t (*fn_IORegistryEntryGetParentEntry)(io_registry_entry_t, const char *, io_registry_entry_t *);
typedef kern_return_t (*fn_IOServiceOpen)(io_service_t, task_port_t, uint32_t, io_connect_t *);
typedef kern_return_t (*fn_IOServiceClose)(io_connect_t);
typedef kern_return_t (*fn_IOConnectCallStructMethod)(io_connect_t, uint32_t, const void *, size_t, void *, size_t *);

typedef struct {
    uint32_t error;
    uint32_t pad;
    uint64_t min_size_bytes;
} ApfsResizeOut;

static void print_statfs(const char *tag, const char *path)
{
    struct statfs st;
    if (statfs(path, &st) == 0) {
        uint64_t total = (uint64_t)st.f_blocks * (uint64_t)st.f_bsize;
        uint64_t avail = (uint64_t)st.f_bavail * (uint64_t)st.f_bsize;
        uint64_t used = total - ((uint64_t)st.f_bfree * (uint64_t)st.f_bsize);
        printf("[%s] %s: total=%.2f GiB (%" PRIu64 " B), used=%.2f GiB, avail=%.2f GiB, dev=%s\n",
               tag, path,
               (double)total / (1024.0 * 1024.0 * 1024.0), total,
               (double)used / (1024.0 * 1024.0 * 1024.0),
               (double)avail / (1024.0 * 1024.0 * 1024.0),
               st.f_mntfromname);
    } else {
        printf("[%s] statfs(%s) failed\n", tag, path);
    }
}

static bool get_cf_string_prop(fn_IORegistryEntryCreateCFProperty fn,
                               io_registry_entry_t entry,
                               const char *key,
                               char *buf,
                               size_t bufsz)
{
    buf[0] = '\0';
    CFStringRef k = CFStringCreateWithCString(kCFAllocatorDefault, key, kCFStringEncodingUTF8);
    if (!k) return false;
    CFTypeRef val = fn(entry, k, kCFAllocatorDefault, 0);
    CFRelease(k);
    if (!val) return false;
    bool ok = false;
    if (CFGetTypeID(val) == CFStringGetTypeID()) {
        ok = CFStringGetCString((CFStringRef)val, buf, (CFIndex)bufsz, kCFStringEncodingUTF8);
    }
    CFRelease(val);
    return ok;
}

static bool get_cf_u64_prop(fn_IORegistryEntryCreateCFProperty fn,
                            io_registry_entry_t entry,
                            const char *key,
                            uint64_t *out)
{
    *out = 0;
    CFStringRef k = CFStringCreateWithCString(kCFAllocatorDefault, key, kCFStringEncodingUTF8);
    if (!k) return false;
    CFTypeRef val = fn(entry, k, kCFAllocatorDefault, 0);
    CFRelease(k);
    if (!val) return false;
    bool ok = false;
    if (CFGetTypeID(val) == CFNumberGetTypeID()) {
        int64_t s = 0;
        if (CFNumberGetValue((CFNumberRef)val, kCFNumberSInt64Type, &s) && s >= 0) {
            *out = (uint64_t)s;
            ok = true;
        }
    }
    CFRelease(val);
    return ok;
}

int main(int argc, char **argv)
{
    bool do_grow = true;
    const char *target_uuid = DEFAULT_DATA_CONTAINER_UUID;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--check") == 0) {
            do_grow = false;
        } else if (strcmp(argv[i], "--grow") == 0) {
            do_grow = true;
        } else if (strcmp(argv[i], "--uuid") == 0 && i + 1 < argc) {
            target_uuid = argv[++i];
        } else {
            fprintf(stderr, "Usage: %s [--check | --grow] [--uuid <container-uuid>]\n", argv[0]);
            return 2;
        }
    }

    void *iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_LAZY);
    if (!iokit) {
        fprintf(stderr, "ERROR: dlopen IOKit failed: %s\n", dlerror());
        return 1;
    }

    fn_IOServiceMatching pMatching = (fn_IOServiceMatching)dlsym(iokit, "IOServiceMatching");
    fn_IOServiceGetMatchingServices pGetSvcs = (fn_IOServiceGetMatchingServices)dlsym(iokit, "IOServiceGetMatchingServices");
    fn_IOIteratorNext pNext = (fn_IOIteratorNext)dlsym(iokit, "IOIteratorNext");
    fn_IOObjectRelease pRelease = (fn_IOObjectRelease)dlsym(iokit, "IOObjectRelease");
    fn_IORegistryEntryCreateCFProperty pGetProp = (fn_IORegistryEntryCreateCFProperty)dlsym(iokit, "IORegistryEntryCreateCFProperty");
    fn_IORegistryEntryGetParentEntry pGetParent = (fn_IORegistryEntryGetParentEntry)dlsym(iokit, "IORegistryEntryGetParentEntry");
    fn_IOServiceOpen pOpen = (fn_IOServiceOpen)dlsym(iokit, "IOServiceOpen");
    fn_IOServiceClose pClose = (fn_IOServiceClose)dlsym(iokit, "IOServiceClose");
    fn_IOConnectCallStructMethod pCallStruct = (fn_IOConnectCallStructMethod)dlsym(iokit, "IOConnectCallStructMethod");

    if (!pMatching || !pGetSvcs || !pNext || !pRelease || !pGetProp || !pGetParent || !pOpen || !pClose || !pCallStruct) {
        fprintf(stderr, "ERROR: failed to resolve required IOKit symbols\n");
        return 1;
    }

    print_statfs("BEFORE", "/private/var");

    CFMutableDictionaryRef match = pMatching("AppleAPFSContainer");
    if (!match) {
        fprintf(stderr, "ERROR: IOServiceMatching(AppleAPFSContainer) failed\n");
        return 1;
    }
    io_iterator_t iter = 0;
    kern_return_t kr = pGetSvcs(0, match, &iter);
    if (kr != KERN_SUCCESS) {
        fprintf(stderr, "ERROR: IOServiceGetMatchingServices failed kr=0x%x\n", kr);
        return 1;
    }

    io_service_t found = 0;
    uint64_t container_sz = 0, parent_sz = 0;
    char found_bsd[64] = {};

    io_service_t svc;
    while ((svc = pNext(iter)) != 0) {
        char uuid[128] = {};
        char bsd[64] = {};
        uint64_t csz = 0, psz = 0;
        (void)get_cf_string_prop(pGetProp, svc, "UUID", uuid, sizeof(uuid));
        (void)get_cf_string_prop(pGetProp, svc, "BSD Name", bsd, sizeof(bsd));
        (void)get_cf_u64_prop(pGetProp, svc, "Size", &csz);

        io_registry_entry_t parent = 0;
        if (pGetParent(svc, "IOService", &parent) == KERN_SUCCESS && parent != 0) {
            if (uuid[0] == '\0') {
                (void)get_cf_string_prop(pGetProp, parent, "UUID", uuid, sizeof(uuid));
            }
            (void)get_cf_u64_prop(pGetProp, parent, "Size", &psz);
            /* Walk up one more level if parent is AppleAPFSContainerScheme */
            if (psz == 0) {
                io_registry_entry_t gp = 0;
                if (pGetParent(parent, "IOService", &gp) == KERN_SUCCESS && gp != 0) {
                    (void)get_cf_u64_prop(pGetProp, gp, "Size", &psz);
                    pRelease(gp);
                }
            }
            pRelease(parent);
        }

        printf("[SCAN] AppleAPFSContainer bsd=%s uuid=%s size=%" PRIu64 " parent_size=%" PRIu64 "\n",
               bsd[0] ? bsd : "-", uuid[0] ? uuid : "-", csz, psz);

        if (strcasecmp(uuid, target_uuid) == 0) {
            found = svc;
            container_sz = csz;
            parent_sz = psz;
            snprintf(found_bsd, sizeof(found_bsd), "%s", bsd);
            break;
        }
        pRelease(svc);
    }
    pRelease(iter);

    if (!found) {
        fprintf(stderr, "ERROR: AppleAPFSContainer with UUID %s not found\n", target_uuid);
        return 1;
    }

    printf("[TARGET] uuid=%s bsd=%s container=%.2f GiB parent=%.2f GiB\n",
           target_uuid,
           found_bsd[0] ? found_bsd : "-",
           (double)container_sz / (1024.0 * 1024.0 * 1024.0),
           (double)parent_sz / (1024.0 * 1024.0 * 1024.0));

    if (!do_grow) {
        printf("[CHECK] dry-run complete (needs_grow=%d)\n", (parent_sz > container_sz) ? 1 : 0);
        pRelease(found);
        return 0;
    }

    if (parent_sz > 0 && container_sz >= parent_sz) {
        printf("[GROW] already at full parent capacity (%" PRIu64 " B); nothing to do.\n", container_sz);
        pRelease(found);
        return 0;
    }

    io_connect_t conn = 0;
    kr = pOpen(found, mach_task_self(), 0, &conn);
    pRelease(found);
    if (kr != KERN_SUCCESS || !conn) {
        fprintf(stderr, "ERROR: IOServiceOpen(AppleAPFSContainer) failed kr=0x%x (uid=%u)\n", kr, (unsigned)getuid());
        return 1;
    }

    uint64_t req_bytes = 0ULL; /* 0 = auto-query parentIOMedia->getSize() in apfs.kext */
    ApfsResizeOut out = {};
    size_t out_sz = sizeof(out);
    kr = pCallStruct(conn, APFS_UC_SELECTOR_CONTAINER_RESIZE, &req_bytes, sizeof(req_bytes), &out, &out_sz);
    pClose(conn);

    printf("[GROW] IOConnectCallStructMethod(sel=2, req=0) -> kr=0x%x out_sz=%zu err=%u min_size=%" PRIu64 "\n",
           kr, out_sz, out.error, out.min_size_bytes);

    if (kr != KERN_SUCCESS || out.error != 0) {
        fprintf(stderr, "ERROR: APFS container resize failed (kr=0x%x err=%u)\n", kr, out.error);
        return 1;
    }

    sync();
    print_statfs("AFTER", "/private/var");
    printf("[GROW] PASS\n");
    return 0;
}
