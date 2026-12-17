/*
 * SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 * violin_bluetool.c (bt@2.6) — Clean-Room `com.apple.BlueTool` XPC Responder &
 * `com.apple.MobileBluetooth.debug` Nested-Dictionary Sync Helper for Xiaomi
 * Pad 7S Pro (`violin` / O81A / XRING O1 / MT6639 E2 / iPadOS 27.0.1 24A446).
 *
 * Verified against 24A446 /usr/sbin/bluetoothd (sha256=cfd94854...):
 *   1. XPC Wire Protocol (0x1004d25e0..0x1004d2c10, 0x100401f14, 0x1004d2914..b58):
 *      - Request dict:
 *          {"kMsgId": "RunBuiltinScript" | "RunCommand",
 *           "kMsgArgs": {"script": "boot"|"init"|"deepsleep", ...}}
 *      - Reply (flat XPC_TYPE_DICTIONARY):
 *          {"result": (int64)0,
 *           "manufacturer": (int64)15,
 *           "firmware": "MT6639-x12_dx3"}
 *   2. Nested `com.apple.MobileBluetooth.debug` schema (DebugPrefs::getBool @
 *      0x1000393c4; flat top-level booleans are silently ignored!):
 *        AE               : DisableExtScans=true, DisableExtAdvertising=true
 *        LE               : DisableADVBuffers=true, DisableMatchBuffers=true
 *        LowPowerCoreScan : DisableLowPowerCoreScan=true,
 *                           DisableLowPowerCoreScanWithLimitedRSSIReading=true,
 *                           DisableLEConnectionStatsV1=true
 *        Scan             : DisableMatchTableConfigV2=true,
 *                           DisableMatchTableConfigV3=true
 *        ScanCore         : EnableScanCore=false
 *        ScanEnhancements : DisableScanEnhancements=true,
 *                           DisableRemoveMultipleDupliateEntries=true,
 *                           KeepDupFilterWhenScanEnable=true
 *        VSCScanParams    : DisableVSCScanParams=true
 *
 * Runs as UserName=mobile (UID 501) on-demand via MachService "com.apple.BlueTool"
 * (zero boot-time cost when bt.enable=0). Also supports `--sync-prefs` (drops root
 * to mobile UID/GID 501 so cfprefsd & file ownership stay mobile:mobile) and
 * `--test-xpc` (live MachService "com.apple.BlueTool" RunBuiltinScript("boot") probe).
 * Zero PrivateFrameworks, zero /var/jb, zero UBSan.
 */

#include <CoreFoundation/CoreFoundation.h>
#include <dispatch/dispatch.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/*
 * Standard Darwin libxpc C ABI (all 21 symbols exported by iOS libSystem.tbd;
 * iPhoneOS SDK omits public <xpc/xpc.h> headers).
 */
typedef void *xpc_object_t;
typedef xpc_object_t xpc_connection_t;
typedef const struct _xpc_type_s *xpc_type_t;
typedef void (^xpc_handler_t)(xpc_object_t object);

extern const struct _xpc_type_s _xpc_type_connection;
extern const struct _xpc_type_s _xpc_type_dictionary;
extern const struct _xpc_type_s _xpc_type_error;

#define XPC_TYPE_CONNECTION (&_xpc_type_connection)
#define XPC_TYPE_DICTIONARY (&_xpc_type_dictionary)
#define XPC_TYPE_ERROR      (&_xpc_type_error)
#define XPC_CONNECTION_MACH_SERVICE_LISTENER (1ULL << 0)

extern xpc_connection_t xpc_connection_create_mach_service(
    const char *name, dispatch_queue_t targetq, uint64_t flags);
extern void xpc_connection_set_target_queue(
    xpc_connection_t connection, dispatch_queue_t targetq);
extern void xpc_connection_set_event_handler(
    xpc_connection_t connection, xpc_handler_t handler);
extern void xpc_connection_resume(xpc_connection_t connection);
extern void xpc_connection_cancel(xpc_connection_t connection);
extern void xpc_connection_send_message(
    xpc_connection_t connection, xpc_object_t message);
extern xpc_object_t xpc_connection_send_message_with_reply_sync(
    xpc_connection_t connection, xpc_object_t message);
extern xpc_type_t xpc_get_type(xpc_object_t object);
extern xpc_object_t xpc_dictionary_create(
    const char *const *keys, const xpc_object_t *values, size_t count);
extern const char *xpc_dictionary_get_string(xpc_object_t xdict, const char *key);
extern int64_t xpc_dictionary_get_int64(xpc_object_t xdict, const char *key);
extern xpc_object_t xpc_dictionary_get_value(xpc_object_t xdict, const char *key);
extern xpc_object_t xpc_dictionary_create_reply(xpc_object_t original);
extern void xpc_dictionary_set_int64(xpc_object_t xdict, const char *key, int64_t value);
extern void xpc_dictionary_set_string(xpc_object_t xdict, const char *key, const char *string);
extern void xpc_dictionary_set_value(xpc_object_t xdict, const char *key, xpc_object_t value);
extern xpc_connection_t xpc_dictionary_get_remote_connection(xpc_object_t xdict);
extern void xpc_release(xpc_object_t object);

#define violin_xpc_create_mach_service xpc_connection_create_mach_service
#define violin_xpc_set_target_queue    xpc_connection_set_target_queue

#define VIOLIN_BT_MANUFACTURER_BROADCOM 15LL
#define VIOLIN_BT_FIRMWARE_VERSION      "MT6639-x12_dx3"

static const char kMobileBtDebugPlistPath[] =
    "/private/var/mobile/Library/Preferences/com.apple.MobileBluetooth.debug.plist";
static const char kMobileBtDebugPlistTmpPath[] =
    "/private/var/mobile/Library/Preferences/.com.apple.MobileBluetooth.debug.plist.tmp";

typedef struct BtDebugKeyVal {
    const char *key;
    bool        val;
} BtDebugKeyVal;

typedef struct BtDebugSection {
    const char          *section;
    const BtDebugKeyVal *entries;
    size_t               count;
} BtDebugSection;

static const BtDebugKeyVal kSecAE[] = {
    { "DisableExtScans",       true },
    { "DisableExtAdvertising", true },
};
static const BtDebugKeyVal kSecLE[] = {
    { "DisableADVBuffers",   true },
    { "DisableMatchBuffers", true },
};
static const BtDebugKeyVal kSecLowPowerCoreScan[] = {
    { "DisableLowPowerCoreScan",                       true },
    { "DisableLowPowerCoreScanWithLimitedRSSIReading", true },
    { "DisableLEConnectionStatsV1",                    true },
};
static const BtDebugKeyVal kSecScan[] = {
    { "DisableMatchTableConfigV2", true },
    { "DisableMatchTableConfigV3", true },
};
static const BtDebugKeyVal kSecScanCore[] = {
    { "EnableScanCore", false },
};
static const BtDebugKeyVal kSecScanEnhancements[] = {
    { "DisableScanEnhancements",              true },
    { "DisableRemoveMultipleDupliateEntries", true }, /* Exact Apple typo in 24A446 bluetoothd! */
    { "KeepDupFilterWhenScanEnable",          true },
};
static const BtDebugKeyVal kSecVSCScanParams[] = {
    { "DisableVSCScanParams", true },
};

static const BtDebugSection kBtDebugSections[] = {
    { "AE",               kSecAE,               sizeof(kSecAE) / sizeof(kSecAE[0]) },
    { "LE",               kSecLE,               sizeof(kSecLE) / sizeof(kSecLE[0]) },
    { "LowPowerCoreScan", kSecLowPowerCoreScan, sizeof(kSecLowPowerCoreScan) / sizeof(kSecLowPowerCoreScan[0]) },
    { "Scan",             kSecScan,             sizeof(kSecScan) / sizeof(kSecScan[0]) },
    { "ScanCore",         kSecScanCore,         sizeof(kSecScanCore) / sizeof(kSecScanCore[0]) },
    { "ScanEnhancements", kSecScanEnhancements, sizeof(kSecScanEnhancements) / sizeof(kSecScanEnhancements[0]) },
    { "VSCScanParams",    kSecVSCScanParams,    sizeof(kSecVSCScanParams) / sizeof(kSecVSCScanParams[0]) },
};

static volatile sig_atomic_t g_stopping = 0;

static void on_term_signal(int sig)
{
    (void)sig;
    g_stopping = 1;
    _exit(0);
}

static CFDictionaryRef build_nested_debug_root(void)
{
    CFMutableDictionaryRef root = CFDictionaryCreateMutable(
        kCFAllocatorDefault,
        (CFIndex)(sizeof(kBtDebugSections) / sizeof(kBtDebugSections[0])),
        &kCFTypeDictionaryKeyCallBacks,
        &kCFTypeDictionaryValueCallBacks);
    if (!root) {
        return NULL;
    }

    for (size_t i = 0; i < sizeof(kBtDebugSections) / sizeof(kBtDebugSections[0]); ++i) {
        const BtDebugSection *sec = &kBtDebugSections[i];
        CFStringRef sec_key = CFStringCreateWithCString(
            kCFAllocatorDefault, sec->section, kCFStringEncodingUTF8);
        CFMutableDictionaryRef sec_dict = CFDictionaryCreateMutable(
            kCFAllocatorDefault, (CFIndex)sec->count,
            &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        if (!sec_key || !sec_dict) {
            if (sec_key) CFRelease(sec_key);
            if (sec_dict) CFRelease(sec_dict);
            CFRelease(root);
            return NULL;
        }
        for (size_t j = 0; j < sec->count; ++j) {
            CFStringRef k = CFStringCreateWithCString(
                kCFAllocatorDefault, sec->entries[j].key, kCFStringEncodingUTF8);
            if (!k) {
                CFRelease(sec_key);
                CFRelease(sec_dict);
                CFRelease(root);
                return NULL;
            }
            CFDictionarySetValue(sec_dict, k, sec->entries[j].val ? kCFBooleanTrue : kCFBooleanFalse);
            CFRelease(k);
        }
        CFDictionarySetValue(root, sec_key, sec_dict);
        CFRelease(sec_key);
        CFRelease(sec_dict);
    }
    return root;
}

static bool write_plist_atomic(CFDictionaryRef root)
{
    CFDataRef xml = CFPropertyListCreateData(
        kCFAllocatorDefault, root, kCFPropertyListXMLFormat_v1_0, 0, NULL);
    if (!xml) {
        return false;
    }

    const UInt8 *bytes = CFDataGetBytePtr(xml);
    CFIndex len = CFDataGetLength(xml);
    bool ok = false;

    int fd = open(kMobileBtDebugPlistTmpPath, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd >= 0 && bytes && len > 0) {
        CFIndex off = 0;
        ok = true;
        while (off < len) {
            ssize_t wr = write(fd, bytes + off, (size_t)(len - off));
            if (wr <= 0) {
                if (wr < 0 && errno == EINTR) {
                    continue;
                }
                ok = false;
                break;
            }
            off += wr;
        }
        if (ok) {
            (void)fsync(fd);
        }
        (void)close(fd);
        if (ok) {
            (void)chmod(kMobileBtDebugPlistTmpPath, 0644);
            if (geteuid() == 0) {
                (void)chown(kMobileBtDebugPlistTmpPath, (uid_t)501, (gid_t)501);
            }
            if (rename(kMobileBtDebugPlistTmpPath, kMobileBtDebugPlistPath) != 0) {
                ok = false;
                (void)unlink(kMobileBtDebugPlistTmpPath);
            }
        } else {
            (void)unlink(kMobileBtDebugPlistTmpPath);
        }
    }
    CFRelease(xml);
    return ok;
}

static bool sync_mobile_bt_debug_prefs(void)
{
    CFDictionaryRef root = build_nested_debug_root();
    if (!root) {
        return false;
    }

    /* 1. Push every nested section into cfprefsd directly (runs as mobile UID 501). */
    CFStringRef domain = CFSTR("com.apple.MobileBluetooth.debug");
    for (size_t i = 0; i < sizeof(kBtDebugSections) / sizeof(kBtDebugSections[0]); ++i) {
        CFStringRef sec_key = CFStringCreateWithCString(
            kCFAllocatorDefault, kBtDebugSections[i].section, kCFStringEncodingUTF8);
        if (sec_key) {
            CFTypeRef sec_val = CFDictionaryGetValue(root, sec_key);
            if (sec_val) {
                CFPreferencesSetAppValue(sec_key, sec_val, domain);
            }
            CFRelease(sec_key);
        }
    }
    bool cf_ok = CFPreferencesAppSynchronize(domain);

    /* 2. Also ensure on-disk XML plist matches exact 7-section nested schema. */
    bool fs_ok = write_plist_atomic(root);
    CFRelease(root);
    return cf_ok || fs_ok;
}

static void handle_xpc_message(xpc_object_t message)
{
    const char *msg_id = xpc_dictionary_get_string(message, "kMsgId");
    const char *script = NULL;
    xpc_object_t args = xpc_dictionary_get_value(message, "kMsgArgs");
    if (args && xpc_get_type(args) == XPC_TYPE_DICTIONARY) {
        script = xpc_dictionary_get_string(args, "script");
    }

    if (script && (strcmp(script, "boot") == 0 || strcmp(script, "init") == 0)) {
        (void)sync_mobile_bt_debug_prefs();
    }

    fprintf(stderr, "violin-bluetool: req kMsgId=%s script=%s -> result=0 mfr=%lld fw=%s\n",
            msg_id ? msg_id : "-",
            script ? script : "-",
            VIOLIN_BT_MANUFACTURER_BROADCOM,
            VIOLIN_BT_FIRMWARE_VERSION);

    xpc_object_t reply = xpc_dictionary_create_reply(message);
    if (!reply) {
        return;
    }

    /* Exact flat reply schema parsed by 24A446 bluetoothd (0x1004d2914..0x1004d2b58) */
    xpc_dictionary_set_int64(reply, "result", 0);
    xpc_dictionary_set_int64(reply, "manufacturer", VIOLIN_BT_MANUFACTURER_BROADCOM);
    xpc_dictionary_set_string(reply, "firmware", VIOLIN_BT_FIRMWARE_VERSION);

    xpc_connection_t peer = xpc_dictionary_get_remote_connection(message);
    if (peer) {
        xpc_connection_send_message(peer, reply);
    }
    xpc_release(reply);
}

static int run_test_xpc_client(void)
{
    dispatch_queue_t q = dispatch_queue_create("org.unixnu.violin.bluetool.test",
                                               DISPATCH_QUEUE_SERIAL);
    xpc_connection_t conn = violin_xpc_create_mach_service("com.apple.BlueTool", q, 0);
    if (!conn) {
        fprintf(stderr, "violin-bluetool: --test-xpc failed to connect to com.apple.BlueTool\n");
        return 1;
    }
    xpc_connection_set_event_handler(conn, ^(xpc_object_t event) {
        (void)event;
    });
    xpc_connection_resume(conn);

    xpc_object_t args = xpc_dictionary_create(NULL, NULL, 0);
    xpc_object_t req = xpc_dictionary_create(NULL, NULL, 0);
    if (!args || !req) {
        if (args) xpc_release(args);
        if (req) xpc_release(req);
        xpc_connection_cancel(conn);
        xpc_release(conn);
        fprintf(stderr, "violin-bluetool: --test-xpc failed to allocate request dict\n");
        return 1;
    }
    xpc_dictionary_set_string(args, "script", "boot");
    xpc_dictionary_set_string(req, "kMsgId", "RunBuiltinScript");
    xpc_dictionary_set_value(req, "kMsgArgs", args);
    xpc_release(args);

    xpc_object_t reply = xpc_connection_send_message_with_reply_sync(conn, req);
    xpc_release(req);

    int rc = 1;
    if (reply && xpc_get_type(reply) == XPC_TYPE_DICTIONARY) {
        int64_t res = xpc_dictionary_get_int64(reply, "result");
        int64_t mfr = xpc_dictionary_get_int64(reply, "manufacturer");
        const char *fw = xpc_dictionary_get_string(reply, "firmware");
        fprintf(stderr, "violin-bluetool: --test-xpc result=%lld mfr=%lld fw=%s\n",
                (long long)res, (long long)mfr, fw ? fw : "-");
        if (res == 0 && mfr == VIOLIN_BT_MANUFACTURER_BROADCOM) {
            rc = 0;
        }
    } else {
        fprintf(stderr, "violin-bluetool: --test-xpc error reply (type=%s)\n",
                (reply && xpc_get_type(reply) == XPC_TYPE_ERROR) ? "XPC_TYPE_ERROR" : "non-dict");
    }

    if (reply) {
        xpc_release(reply);
    }
    xpc_connection_cancel(conn);
    xpc_release(conn);
    return rc;
}

int main(int argc, char **argv)
{
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_term_signal;
    sigemptyset(&sa.sa_mask);
    (void)sigaction(SIGTERM, &sa, NULL);
    (void)sigaction(SIGINT, &sa, NULL);

    setvbuf(stderr, NULL, _IOLBF, 0);

    for (int i = 1; i < argc; ++i) {
        if (argv[i] && strcmp(argv[i], "--sync-prefs") == 0) {
            if (getuid() == 0) {
                (void)setgid((gid_t)501);
                (void)setuid((uid_t)501);
            }
            bool ok = sync_mobile_bt_debug_prefs();
            fprintf(stderr, "violin-bluetool: --sync-prefs ok=%d uid=%u gid=%u\n",
                    ok ? 1 : 0, (unsigned)getuid(), (unsigned)getgid());
            return ok ? 0 : 1;
        }
        if (argv[i] && strcmp(argv[i], "--test-xpc") == 0) {
            return run_test_xpc_client();
        }
    }

    (void)sync_mobile_bt_debug_prefs();

    dispatch_queue_t q = dispatch_queue_create("org.unixnu.violin.bluetool.xpc",
                                               DISPATCH_QUEUE_SERIAL);
    xpc_connection_t listener = violin_xpc_create_mach_service(
        "com.apple.BlueTool", q, XPC_CONNECTION_MACH_SERVICE_LISTENER);
    if (!listener) {
        fprintf(stderr, "violin-bluetool: failed to bind MachService com.apple.BlueTool\n");
        return 1;
    }

    xpc_connection_set_event_handler(listener, ^(xpc_object_t peer) {
        xpc_type_t ptype = xpc_get_type(peer);
        if (ptype == XPC_TYPE_ERROR) {
            return;
        }
        if (ptype != XPC_TYPE_CONNECTION) {
            return;
        }
        xpc_connection_t conn = (xpc_connection_t)peer;
        if (q) {
            violin_xpc_set_target_queue(conn, q);
        }
        xpc_connection_set_event_handler(conn, ^(xpc_object_t msg) {
            xpc_type_t mtype = xpc_get_type(msg);
            if (mtype == XPC_TYPE_DICTIONARY) {
                handle_xpc_message(msg);
            } else if (mtype == XPC_TYPE_ERROR) {
                xpc_connection_cancel(conn);
            }
        });
        xpc_connection_resume(conn);
    });
    xpc_connection_resume(listener);

    fprintf(stderr, "violin-bluetool: serving com.apple.BlueTool (bt@2.6 MT6639 uid=%u)\n",
            (unsigned)getuid());
    dispatch_main();
}
