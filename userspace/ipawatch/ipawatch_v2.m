// SPDX-License-Identifier: GPL-3.0-or-later
// UniXNU persistent IPA installer daemon v2 (/usr/libexec/unixnu-ipawatch) for iPadOS 27 (24A446).
//
// Fixes all 3 24A446 root causes that previously caused "MobileInstallation user domain unavailable":
//   1. Loads InstalledContentLibrary.framework BEFORE MobileInstallation.framework and resolves
//      MIInstallationDomainSystemShared (=2, matching Sandbox.kext /private/var/containers/Bundle/Application/)
//      via ViolinIpawatchCore.h (never fails with "user domain unavailable").
//   2. Extracts CFBundleIdentifier directly from ZIP Payload/<App>.app/Info.plist (ViolinIpaZipCore.h + zlib)
//      and supplies MIAppIdentity + CFBundleIdentifier in MIInstallOptions.
//   3. Probes 24A446 MIInstallerClient selector installURL:identity:targetingDomain:withOptions:returningResultInfo:completion:
//      (with legacy options: fallback), cleans stale UserPrivate containers, places _TrollStore marker strictly
//      on the matching bundleId container, and refreshes LaunchServices user DB if not yet registered.
//
// Modes:
//   /usr/libexec/unixnu-ipawatch                  -> persistent daemon polling /private/var/db/violin_ipa/.install
//   /usr/libexec/unixnu-ipawatch --install <ipa>  -> one-shot CLI install (returns 0 on success)
//   /usr/libexec/unixnu-ipawatch --self-check     -> verify 24A446 InstalledContentLibrary / MIInstallerClient ABI
#import <Foundation/Foundation.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <stdarg.h>
#import <stdio.h>
#import <stdlib.h>
#import <string.h>
#import <sys/stat.h>
#import <unistd.h>
#import <zlib.h>

#include "ViolinIpawatchCore.h"
#include "ViolinIpaZipCore.h"

@class MIAppIdentity, MIInstallOptions, LSRecordPromise;

@protocol ViolinMIInstallerClient24A446
@optional
- (void)installURL:(NSURL *)url
          identity:(MIAppIdentity *)identity
   targetingDomain:(NSUInteger)domain
       withOptions:(MIInstallOptions *)options
returningResultInfo:(BOOL)returnInfo
        completion:(void (^)(BOOL, NSArray *, LSRecordPromise *, NSError *))completion;
- (void)installURL:(NSURL *)url
          identity:(MIAppIdentity *)identity
   targetingDomain:(NSUInteger)domain
           options:(MIInstallOptions *)options
returningResultInfo:(BOOL)returnInfo
        completion:(void (^)(BOOL, NSArray *, LSRecordPromise *, NSError *))completion;
- (void)uninstallIdentifiers:(NSArray<NSString *> *)identifiers
                 withOptions:(NSDictionary *)options
                  completion:(void (^)(NSDictionary *, NSError *))completion;
@end

@interface NSObject (UniXNUMIPrivateV2)
+ (id)defaultWorkspace;
- (BOOL)uninstallApplication:(NSString *)identifier withOptions:(NSDictionary *)options;
- (BOOL)_LSPrivateRebuildApplicationDatabasesForSystemApps:(BOOL)sys internal:(BOOL)internal user:(BOOL)user;
+ (id)applicationProxyForIdentifier:(NSString *)identifier;
- (BOOL)isInstalled;
+ (id<ViolinMIInstallerClient24A446>)installerWithProgressBlock:(void (^)(NSDictionary *))block;
- (instancetype)initWithLegacyOptionsDictionary:(NSDictionary *)dict;
- (instancetype)initWithBundleID:(NSString *)bundleID;
- (void)setBundleIdentifier:(NSString *)bundleID;
- (NSString *)bundleIdentifier;
@end

typedef NSString *(*MIStringForDomainFn)(NSUInteger domain);

static NSString *const kTriggerDir            = @"/private/var/db/violin_ipa";
static NSString *const kTriggerPath           = @"/private/var/db/violin_ipa/.install";
static NSString *const kStatusPath            = @"/private/var/db/violin_ipa_status";
static NSString *const kDiagLogPath           = @"/private/var/db/violin_ipa_last.log";
static NSString *const kContainersDir         = @"/private/var/containers/Bundle/Application";
static NSString *const kPrivateContainersDir  = @"/private/var/mobile/Containers/Bundle/Application";

static NSMutableString *gDiagBuf = nil;
static MIStringForDomainFn gDomainNameFn = NULL;

static void resetDiagLog(void) {
    gDiagBuf = [NSMutableString string];
}

static void ipaLog(NSString *fmt, ...) NS_FORMAT_FUNCTION(1, 2);
static void ipaLog(NSString *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    NSString *msg = [[NSString alloc] initWithFormat:fmt arguments:ap];
    va_end(ap);
    fprintf(stderr, "[unixnu-ipawatch] %s\n", msg.UTF8String);
    fflush(stderr);
    NSLog(@"[VIOLIN_IPAINST] %@", msg);
    if (!gDiagBuf) gDiagBuf = [NSMutableString string];
    [gDiagBuf appendFormat:@"%@\n", msg];
    [gDiagBuf writeToFile:kDiagLogPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
    chmod(kDiagLogPath.fileSystemRepresentation, 0644);
}

static void writeStatus(NSString *msg) {
    NSString *line = [msg hasSuffix:@"\n"] ? msg : [msg stringByAppendingString:@"\n"];
    [line writeToFile:kStatusPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
    chmod(kStatusPath.fileSystemRepresentation, 0644);
    ipaLog(@"STATUS: %@", msg);
}

static const char *domainNameBridge(uint64_t domain) {
    if (!gDomainNameFn) return NULL;
    NSString *s = gDomainNameFn((NSUInteger)domain);
    return s ? s.UTF8String : NULL;
}

static NSUInteger resolveSystemSharedDomain(void *iclHandle, void *miHandle) {
    MIStringForDomainFn fn = NULL;
    if (iclHandle) fn = (MIStringForDomainFn)dlsym(iclHandle, "MIStringForInstallationDomain");
    if (!fn && miHandle) fn = (MIStringForDomainFn)dlsym(miHandle, "MIStringForInstallationDomain");
    if (!fn) fn = (MIStringForDomainFn)dlsym(RTLD_DEFAULT, "MIStringForInstallationDomain");

    gDomainNameFn = fn;
    uint64_t dom = VIOLIN_MI_DOMAIN_SYSTEM_SHARED_DEFAULT;
    bool matched = violin_ipawatch_resolve_domain(fn ? domainNameBridge : NULL, &dom);
    gDomainNameFn = NULL;

    if (matched && fn) {
        NSString *val = fn((NSUInteger)dom);
        ipaLog(@"Resolved SystemShared domain=%llu (%@)", (unsigned long long)dom, val ?: @"?");
    } else {
        ipaLog(@"Using default 24A446 MIInstallationDomainSystemShared=%llu", (unsigned long long)dom);
    }
    return (NSUInteger)dom;
}

static NSString *extractBundleIdFromIpa(NSString *ipaPath) {
    FILE *fp = fopen(ipaPath.fileSystemRepresentation, "rb");
    if (!fp) {
        ipaLog(@"fopen failed for %@", ipaPath);
        return nil;
    }
    NSString *result = nil;
    uint8_t *tail = NULL;
    uint8_t *cd = NULL;
    uint8_t *comp = NULL;
    uint8_t *raw = NULL;
    do {
        if (fseeko(fp, 0, SEEK_END) != 0) break;
        off_t fsz_o = ftello(fp);
        if (fsz_o < 22) break;
        uint64_t fsz = (uint64_t)fsz_o;

        size_t tail_len = (fsz > 65557ULL) ? 65557U : (size_t)fsz;
        uint64_t tail_off = fsz - tail_len;
        tail = (uint8_t *)malloc(tail_len);
        if (!tail) break;
        if (fseeko(fp, (off_t)tail_off, SEEK_SET) != 0) break;
        if (fread(tail, 1, tail_len, fp) != tail_len) break;

        ViolinZipEocd eocd;
        if (!violin_zip_find_eocd(tail, tail_len, tail_off, fsz, &eocd)) {
            ipaLog(@"ZIP EOCD not found in %@", ipaPath);
            break;
        }
        cd = (uint8_t *)malloc(eocd.cd_size);
        if (!cd) break;
        if (fseeko(fp, (off_t)eocd.cd_offset, SEEK_SET) != 0) break;
        if (fread(cd, 1, eocd.cd_size, fp) != eocd.cd_size) break;

        ViolinIpaZipEntry ent;
        if (!violin_zip_find_info_plist_in_cd(cd, eocd.cd_size, eocd.total_entries, fsz, &ent)) {
            ipaLog(@"Payload/*.app/Info.plist not found in %@", ipaPath);
            break;
        }
        uint8_t lfh[30];
        if (fseeko(fp, (off_t)ent.local_hdr_off, SEEK_SET) != 0) break;
        if (fread(lfh, 1, sizeof(lfh), fp) != sizeof(lfh)) break;
        if (!violin_zip_resolve_local_data(lfh, fsz, &ent)) {
            ipaLog(@"ZIP local header mismatch in %@", ipaPath);
            break;
        }
        comp = (uint8_t *)malloc(ent.comp_size);
        if (!comp) break;
        if (fseeko(fp, (off_t)ent.data_off, SEEK_SET) != 0) break;
        if (fread(comp, 1, ent.comp_size, fp) != ent.comp_size) break;

        NSData *plistData = nil;
        if (ent.method == VIOLIN_ZIP_METHOD_STORE) {
            plistData = [NSData dataWithBytes:comp length:ent.uncomp_size];
        } else {
            raw = (uint8_t *)malloc(ent.uncomp_size);
            if (!raw) break;
            z_stream zs;
            memset(&zs, 0, sizeof(zs));
            zs.next_in = comp;
            zs.avail_in = ent.comp_size;
            zs.next_out = raw;
            zs.avail_out = ent.uncomp_size;
            if (inflateInit2(&zs, -MAX_WBITS) == Z_OK) {
                int zrc = inflate(&zs, Z_FINISH);
                inflateEnd(&zs);
                if (zrc == Z_STREAM_END && zs.total_out == ent.uncomp_size) {
                    plistData = [NSData dataWithBytes:raw length:ent.uncomp_size];
                } else {
                    ipaLog(@"zlib inflate failed zrc=%d out=%lu/%u", zrc, (unsigned long)zs.total_out, ent.uncomp_size);
                }
            }
        }
        if (!plistData) break;
        NSError *perr = nil;
        id plist = [NSPropertyListSerialization propertyListWithData:plistData
                                                             options:NSPropertyListImmutable
                                                              format:NULL
                                                               error:&perr];
        if ([plist isKindOfClass:[NSDictionary class]]) {
            id bid = plist[@"CFBundleIdentifier"];
            if ([bid isKindOfClass:[NSString class]] && [bid length] > 0) {
                result = (NSString *)bid;
            }
        } else {
            ipaLog(@"Info.plist parse failed: %@", perr.description ?: @"not a dict");
        }
    } while (0);
    free(raw);
    free(comp);
    free(cd);
    free(tail);
    fclose(fp);
    return result;
}

static NSSet<NSString *> *snapshotContainers(void) {
    NSArray<NSString *> *items = [NSFileManager.defaultManager contentsOfDirectoryAtPath:kContainersDir error:nil];
    return items ? [NSSet setWithArray:items] : [NSSet set];
}

static NSString *findContainerInRoot(NSString *root, NSString *bundleId) {
    if (!root.length || !bundleId.length) return nil;
    NSFileManager *fm = NSFileManager.defaultManager;
    NSArray<NSString *> *entries = [fm contentsOfDirectoryAtPath:root error:nil];
    if (!entries) return nil;
    for (NSString *name in entries) {
        NSString *full = [root stringByAppendingPathComponent:name];
        NSArray<NSString *> *sub = [fm contentsOfDirectoryAtPath:full error:nil];
        for (NSString *item in sub) {
            if (![item hasSuffix:@".app"]) continue;
            NSString *plist = [[full stringByAppendingPathComponent:item]
                stringByAppendingPathComponent:@"Info.plist"];
            NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:plist];
            if ([d[@"CFBundleIdentifier"] isEqualToString:bundleId]) {
                return full;
            }
        }
    }
    return nil;
}

static NSString *findContainerForBundleId(NSString *bundleId, NSSet<NSString *> *before) {
    if (bundleId.length > 0) {
        NSString *exact = findContainerInRoot(kContainersDir, bundleId);
        if (exact) return exact;
    }
    NSFileManager *fm = NSFileManager.defaultManager;
    NSArray<NSString *> *after = [fm contentsOfDirectoryAtPath:kContainersDir error:nil];
    if (!after) return nil;
    for (NSString *name in after) {
        if (![before containsObject:name]) {
            return [kContainersDir stringByAppendingPathComponent:name];
        }
    }
    return nil;
}

static NSString *bundleIdInContainer(NSString *container) {
    if (!container) return @"unknown";
    NSFileManager *fm = NSFileManager.defaultManager;
    NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:container error:nil];
    for (NSString *item in items) {
        if ([item hasSuffix:@".app"]) {
            NSString *plist = [[container stringByAppendingPathComponent:item]
                stringByAppendingPathComponent:@"Info.plist"];
            NSDictionary *d = [NSDictionary dictionaryWithContentsOfFile:plist];
            if ([d[@"CFBundleIdentifier"] isKindOfClass:[NSString class]]) {
                return d[@"CFBundleIdentifier"];
            }
        }
    }
    return @"unknown";
}

static void cleanupStalePrivateInstall(NSString *bundleId) {
    if (!bundleId.length) return;
    NSString *privContainer = findContainerInRoot(kPrivateContainersDir, bundleId);
    if (!privContainer) return;
    ipaLog(@"Found stale UserPrivate install for %@ at %@; cleaning before SystemShared install",
           bundleId, privContainer);

    dlopen("/System/Library/PrivateFrameworks/MobileInstallation.framework/MobileInstallation", RTLD_NOW);
    Class clientClass = NSClassFromString(@"MIInstallerClient");
    if (clientClass && [clientClass respondsToSelector:@selector(installerWithProgressBlock:)]) {
        id<ViolinMIInstallerClient24A446> client = [clientClass installerWithProgressBlock:^(NSDictionary *i) { (void)i; }];
        if ([(id)client respondsToSelector:@selector(uninstallIdentifiers:withOptions:completion:)]) {
            dispatch_semaphore_t sem = dispatch_semaphore_create(0);
            [client uninstallIdentifiers:@[bundleId] withOptions:@{} completion:^(NSDictionary *res, NSError *err) {
                (void)res;
                ipaLog(@"Stale UserPrivate uninstall(%@) err=%@", bundleId, err ? err.description : @"none");
                dispatch_semaphore_signal(sem);
            }];
            dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, 60 * NSEC_PER_SEC));
        }
    }
    NSFileManager *fm = NSFileManager.defaultManager;
    if ([fm fileExistsAtPath:privContainer]) {
        NSError *rmErr = nil;
        if (![fm removeItemAtPath:privContainer error:&rmErr]) {
            ipaLog(@"Could not remove leftover private container %@: %@", privContainer, rmErr.description ?: @"err");
        }
    }
}

static BOOL failInstall(NSError **outErr, NSInteger code, NSString *message) {
    if (outErr) {
        *outErr = [NSError errorWithDomain:@"org.unixnu.ipawatch" code:code
                                userInfo:@{NSLocalizedDescriptionKey: message}];
    }
    return NO;
}

static BOOL installViaMobileInstallation(NSURL *ipaURL, NSString *bundleId, NSError **outErr) {
    void *icl = dlopen("/System/Library/PrivateFrameworks/InstalledContentLibrary.framework/InstalledContentLibrary", RTLD_NOW);
    void *mi = dlopen("/System/Library/PrivateFrameworks/MobileInstallation.framework/MobileInstallation", RTLD_NOW);
    if (!mi) {
        return failInstall(outErr, 10, [NSString stringWithFormat:@"dlopen MobileInstallation: %s", dlerror() ?: "?"]);
    }

    NSUInteger domain = resolveSystemSharedDomain(icl, mi);

    Class optionsClass = NSClassFromString(@"MIInstallOptions");
    Class clientClass = NSClassFromString(@"MIInstallerClient");
    Class identClass = NSClassFromString(@"MIAppIdentity");
    if (!optionsClass || !clientClass ||
        ![optionsClass instancesRespondToSelector:@selector(initWithLegacyOptionsDictionary:)] ||
        ![clientClass respondsToSelector:@selector(installerWithProgressBlock:)]) {
        return failInstall(outErr, 12, @"24A446 MobileInstallation client or options unavailable");
    }

    NSMutableDictionary *legacy = [NSMutableDictionary dictionaryWithDictionary:@{
        @"PackageType": @"Customer",
        @"UserInitiated": @YES,
    }];
    if (bundleId.length > 0) {
        legacy[@"CFBundleIdentifier"] = bundleId;
    }
    id options = [[optionsClass alloc] initWithLegacyOptionsDictionary:legacy];
    if (bundleId.length > 0 && [options respondsToSelector:@selector(setBundleIdentifier:)]) {
        if (![options respondsToSelector:@selector(bundleIdentifier)] || ![options bundleIdentifier].length) {
            [options setBundleIdentifier:bundleId];
        }
    }
    id identity = nil;
    if (bundleId.length > 0 && identClass && [identClass instancesRespondToSelector:@selector(initWithBundleID:)]) {
        identity = [[identClass alloc] initWithBundleID:bundleId];
    }

    id<ViolinMIInstallerClient24A446> client = [clientClass installerWithProgressBlock:^(NSDictionary *info) {
        (void)info;
    }];
    SEL selWith = @selector(installURL:identity:targetingDomain:withOptions:returningResultInfo:completion:);
    SEL selNoWith = @selector(installURL:identity:targetingDomain:options:returningResultInfo:completion:);
    BOOL hasWith = [(id)client respondsToSelector:selWith];
    BOOL hasNoWith = [(id)client respondsToSelector:selNoWith];
    ipaLog(@"MIInstallerClient: domain=%lu bundleId=%@ ident=%@ withOptions=%d options=%d",
           (unsigned long)domain, bundleId ?: @"(nil)", identity ? @"yes" : @"no", hasWith, hasNoWith);
    if (!options || (!hasWith && !hasNoWith)) {
        return failInstall(outErr, 13, @"24A446 MobileInstallation install selector unavailable");
    }

    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block BOOL installed = NO;
    __block NSError *replyError = nil;
    void (^completion)(BOOL, NSArray *, LSRecordPromise *, NSError *) =
        ^(BOOL success, NSArray *info, LSRecordPromise *promise, NSError *error) {
            (void)info;
            (void)promise;
            installed = success;
            replyError = error;
            dispatch_semaphore_signal(sem);
        };

    if (hasWith) {
        [client installURL:ipaURL identity:identity targetingDomain:domain
               withOptions:options returningResultInfo:NO completion:completion];
    } else {
        [client installURL:ipaURL identity:identity targetingDomain:domain
                   options:options returningResultInfo:NO completion:completion];
    }

    if (dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, 180 * NSEC_PER_SEC)) != 0) {
        return failInstall(outErr, 14, @"MobileInstallation reply timed out");
    }
    if (replyError) {
        if (outErr) *outErr = replyError;
        ipaLog(@"MIInstallerClient failed: %@", replyError.description);
        return NO;
    }
    ipaLog(@"MIInstallerClient returned installed=%d", installed);
    return installed || failInstall(outErr, 15, @"MobileInstallation rejected install without an NSError");
}

static void refreshLaunchServicesIfNeeded(NSString *bundleId) {
    dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_NOW);
    Class wsCls = objc_getClass("LSApplicationWorkspace");
    id workspace = (wsCls && [wsCls respondsToSelector:@selector(defaultWorkspace)])
                       ? [wsCls defaultWorkspace]
                       : nil;
    if (!workspace || ![workspace respondsToSelector:@selector(_LSPrivateRebuildApplicationDatabasesForSystemApps:internal:user:)]) {
        return;
    }
    BOOL registered = NO;
    Class proxyCls = objc_getClass("LSApplicationProxy");
    if (bundleId.length > 0 && proxyCls && [proxyCls respondsToSelector:@selector(applicationProxyForIdentifier:)]) {
        id proxy = [proxyCls applicationProxyForIdentifier:bundleId];
        if (proxy && [proxy respondsToSelector:@selector(isInstalled)] && [proxy isInstalled]) {
            registered = YES;
        }
    }
    if (!registered) {
        ipaLog(@"Refreshing LaunchServices user DB for %@", bundleId ?: @"(app)");
        [workspace _LSPrivateRebuildApplicationDatabasesForSystemApps:NO internal:NO user:YES];
    }
}

static BOOL installOneIpa(NSString *ipaPath) {
    resetDiagLog();
    NSFileManager *fm = NSFileManager.defaultManager;
    if (!ipaPath.length || ![fm fileExistsAtPath:ipaPath]) {
        writeStatus([NSString stringWithFormat:@"ERR missing_ipa %@", ipaPath ?: @"(empty)"]);
        return NO;
    }

    NSString *bundleId = extractBundleIdFromIpa(ipaPath);
    ipaLog(@"installOneIpa path=%@ bundleId=%@ uid=%u euid=%u",
           ipaPath, bundleId ?: @"(unknown)", getuid(), geteuid());
    writeStatus([NSString stringWithFormat:@"INSTALLING %@", ipaPath]);

    cleanupStalePrivateInstall(bundleId);

    NSSet<NSString *> *before = snapshotContainers();
    NSString *tmpDir = [NSString stringWithFormat:@"/private/var/tmp/mi_stage_%@", NSUUID.UUID.UUIDString];
    NSError *err = nil;
    if (![fm createDirectoryAtPath:tmpDir withIntermediateDirectories:YES
                        attributes:@{NSFilePosixPermissions: @0755} error:&err]) {
        writeStatus([NSString stringWithFormat:@"ERR tmpdir %@", err.localizedDescription ?: @"unknown"]);
        return NO;
    }
    chmod(tmpDir.fileSystemRepresentation, 0755);
    NSString *tmpCopy = [tmpDir stringByAppendingPathComponent:@"install.ipa"];
    BOOL ok = NO;
    @try {
        if ([fm copyItemAtPath:ipaPath toPath:tmpCopy error:&err]) {
            chmod(tmpCopy.fileSystemRepresentation, 0644);
            ok = installViaMobileInstallation([NSURL fileURLWithPath:tmpCopy], bundleId, &err);
        }
    } @catch (NSException *ex) {
        err = [NSError errorWithDomain:@"org.unixnu.ipawatch" code:99
                              userInfo:@{NSLocalizedDescriptionKey: ex.description ?: @"exception"}];
        ok = NO;
    } @finally {
        [fm removeItemAtPath:tmpDir error:nil];
    }

    if (!ok) {
        writeStatus([NSString stringWithFormat:@"FAIL %@ err=%@",
                     ipaPath, err ? err.description : @"unknown"]);
        return NO;
    }

    NSString *container = findContainerForBundleId(bundleId, before);
    NSString *bid = bundleId.length > 0 ? bundleId : bundleIdInContainer(container);
    if (container) {
        NSString *marker = [container stringByAppendingPathComponent:@"_TrollStore"];
        if (![fm fileExistsAtPath:marker]) {
            [[NSData data] writeToFile:marker atomically:YES];
            chmod(marker.fileSystemRepresentation, 0644);
        }
    }
    refreshLaunchServicesIfNeeded(bid);

    if (violin_ipawatch_should_unlink_src(ipaPath.UTF8String, kStatusPath.UTF8String)) {
        [fm removeItemAtPath:ipaPath error:nil];
    }
    writeStatus([NSString stringWithFormat:@"OK bundle=%@ container=%@ src=%@",
                 bid ?: @"unknown", container ?: @"none", ipaPath]);
    return YES;
}

static void processOneTrigger(void) {
    NSFileManager *fm = NSFileManager.defaultManager;
    if (![fm fileExistsAtPath:kTriggerPath]) {
        return;
    }
    NSError *readErr = nil;
    NSString *raw = [NSString stringWithContentsOfFile:kTriggerPath
                                              encoding:NSUTF8StringEncoding
                                                 error:&readErr];
    [fm removeItemAtPath:kTriggerPath error:nil];
    if (!raw) {
        writeStatus([NSString stringWithFormat:@"ERR read_trigger %@", readErr.localizedDescription ?: @"unknown"]);
        return;
    }
    char trimmed[4096];
    if (!violin_ipawatch_trim_trigger(raw.UTF8String, trimmed, sizeof(trimmed))) {
        writeStatus(@"ERR invalid_trigger_path");
        return;
    }
    installOneIpa([NSString stringWithUTF8String:trimmed]);
}

static int runSelfCheck(void) {
    resetDiagLog();
    void *icl = dlopen("/System/Library/PrivateFrameworks/InstalledContentLibrary.framework/InstalledContentLibrary", RTLD_NOW);
    void *mi = dlopen("/System/Library/PrivateFrameworks/MobileInstallation.framework/MobileInstallation", RTLD_NOW);
    if (!mi) {
        ipaLog(@"SELF_CHECK FAIL: dlopen MobileInstallation failed: %s", dlerror() ?: "?");
        return 1;
    }
    NSUInteger domain = resolveSystemSharedDomain(icl, mi);
    Class optionsClass = NSClassFromString(@"MIInstallOptions");
    Class clientClass = NSClassFromString(@"MIInstallerClient");
    Class identClass = NSClassFromString(@"MIAppIdentity");
    id<ViolinMIInstallerClient24A446> client =
        (clientClass && [clientClass respondsToSelector:@selector(installerWithProgressBlock:)])
            ? [clientClass installerWithProgressBlock:^(NSDictionary *i) { (void)i; }]
            : nil;
    BOOL hasWith = [(id)client respondsToSelector:@selector(installURL:identity:targetingDomain:withOptions:returningResultInfo:completion:)];
    BOOL hasNoWith = [(id)client respondsToSelector:@selector(installURL:identity:targetingDomain:options:returningResultInfo:completion:)];
    BOOL ok = (domain == 2 && optionsClass != Nil && client != nil && (hasWith || hasNoWith));
    printf("IPAWATCH_V2_SELF_CHECK ok=%d icl=%d mi=%d domain=%lu ident=%d withOptions=%d options=%d\n",
           ok ? 1 : 0, icl ? 1 : 0, mi ? 1 : 0, (unsigned long)domain,
           identClass ? 1 : 0, hasWith ? 1 : 0, hasNoWith ? 1 : 0);
    return ok ? 0 : 1;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc >= 2 && strcmp(argv[1], "--self-check") == 0) {
            return runSelfCheck();
        }
        if (argc >= 3 && strcmp(argv[1], "--install") == 0) {
            return installOneIpa(@(argv[2])) ? 0 : 1;
        }
        [NSFileManager.defaultManager createDirectoryAtPath:kTriggerDir
                                withIntermediateDirectories:YES
                                                 attributes:@{NSFilePosixPermissions: @0755}
                                                      error:nil];
        chmod(kTriggerDir.fileSystemRepresentation, 0755);
        writeStatus(@"READY v2");
    }
    for (;;) {
        if (access(kTriggerPath.fileSystemRepresentation, F_OK) == 0) {
            @autoreleasepool {
                processOneTrigger();
            }
        }
        usleep(500000);
    }
    return 0;
}
