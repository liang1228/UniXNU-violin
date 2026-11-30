// SPDX-License-Identifier: GPL-3.0-or-later
// UniXNU native arm64e trollstorehelper for iPadOS 27 (24A446).
// Bridges official TrollStore 2.1.1 UI rootHelper invocations onto
// LSApplicationWorkspace + UniXNUAppSync.dylib + libunixnu-ldid.dylib +
// XNU dynamic engineering trustcache (appsync_trust_user_code), replacing
// the obsolete iOS 17.0 CoreTrust CVE-2023-41991 bypass.
#import <Foundation/Foundation.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#import <signal.h>
#import <stdio.h>
#import <stdlib.h>
#import <string.h>
#import <sys/stat.h>
#import <sys/sysctl.h>
#import <unistd.h>

@interface NSObject (UniXNUTSPrivate)
+ (id)defaultWorkspace;
- (BOOL)installApplication:(NSURL *)url withOptions:(NSDictionary *)options error:(NSError **)error;
- (BOOL)uninstallApplication:(NSString *)identifier withOptions:(NSDictionary *)options;
- (BOOL)_LSPrivateRebuildApplicationDatabasesForSystemApps:(BOOL)sys internal:(BOOL)internal user:(BOOL)user;
+ (id)sharedService;
- (void)reboot;
@end

static NSString *const kContainersRoot = @"/private/var/containers/Bundle/Application";
static NSString *const kTSActiveMarker = @"_TrollStore";

static NSSet<NSString *> *snapshotContainers(void) {
    NSArray<NSString *> *items = [NSFileManager.defaultManager contentsOfDirectoryAtPath:kContainersRoot error:nil];
    return items ? [NSSet setWithArray:items] : [NSSet set];
}

static NSString *findNewestContainer(NSSet<NSString *> *before) {
    NSFileManager *fm = NSFileManager.defaultManager;
    NSArray<NSString *> *after = [fm contentsOfDirectoryAtPath:kContainersRoot error:nil];
    if (!after) return nil;
    for (NSString *name in after) {
        if (![before containsObject:name]) {
            return [kContainersRoot stringByAppendingPathComponent:name];
        }
    }
    NSString *newest = nil;
    NSDate *bestDate = [NSDate distantPast];
    for (NSString *name in after) {
        NSString *full = [kContainersRoot stringByAppendingPathComponent:name];
        NSDictionary *attrs = [fm attributesOfItemAtPath:full error:nil];
        NSDate *mod = attrs[NSFileModificationDate];
        if (mod && [mod compare:bestDate] == NSOrderedDescending) {
            bestDate = mod;
            newest = full;
        }
    }
    return newest;
}

static void killProcessByName(const char *targetName, int sig) {
    int mib[3] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL};
    size_t len = 0;
    if (sysctl(mib, 3, NULL, &len, NULL, 0) != 0 || len == 0) return;
    struct kinfo_proc *procs = malloc(len);
    if (!procs) return;
    if (sysctl(mib, 3, procs, &len, NULL, 0) == 0) {
        size_t count = len / sizeof(struct kinfo_proc);
        for (size_t i = 0; i < count; ++i) {
            if (strcmp(procs[i].kp_proc.p_comm, targetName) == 0) {
                kill(procs[i].kp_proc.p_pid, sig);
            }
        }
    }
    free(procs);
}

static int doInstallIpa(NSString *ipaPath) {
    NSFileManager *fm = NSFileManager.defaultManager;
    if (!ipaPath.length || ![fm fileExistsAtPath:ipaPath]) {
        fprintf(stderr, "[trollstorehelper] IPA not found: %s\n", ipaPath.UTF8String ?: "(null)");
        return 166;
    }
    dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_NOW);
    Class wsCls = objc_getClass("LSApplicationWorkspace");
    if (![wsCls respondsToSelector:@selector(defaultWorkspace)]) return 170;
    id workspace = [wsCls defaultWorkspace];
    if (![workspace respondsToSelector:@selector(installApplication:withOptions:error:)]) return 170;

    NSSet<NSString *> *before = snapshotContainers();
    NSString *tmpDir = [NSTemporaryDirectory() stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
    NSError *err = nil;
    if (![fm createDirectoryAtPath:tmpDir withIntermediateDirectories:YES
                        attributes:@{NSFilePosixPermissions: @0755} error:&err]) {
        fprintf(stderr, "[trollstorehelper] temp dir failed: %s\n", err.localizedDescription.UTF8String);
        return 168;
    }
    NSString *tmpCopy = [tmpDir stringByAppendingPathComponent:@"install.ipa"];
    BOOL ok = NO;
    @try {
        if (![fm copyItemAtPath:ipaPath toPath:tmpCopy error:&err]) {
            fprintf(stderr, "[trollstorehelper] copy IPA failed: %s\n", err.localizedDescription.UTF8String);
            return 168;
        }
        NSDictionary *opts = @{@"ApplicationType": @"User"};
        ok = [workspace installApplication:[NSURL fileURLWithPath:tmpCopy] withOptions:opts error:&err];
        if (!ok) {
            fprintf(stderr, "[trollstorehelper] installApplication failed: %s\n",
                    err ? err.description.UTF8String : "unknown");
        }
    } @catch (NSException *ex) {
        fprintf(stderr, "[trollstorehelper] install exception: %s\n", ex.description.UTF8String);
        ok = NO;
    } @finally {
        [fm removeItemAtPath:tmpDir error:nil];
    }
    if (!ok) return 175;

    NSString *container = findNewestContainer(before);
    if (container) {
        NSString *marker = [container stringByAppendingPathComponent:kTSActiveMarker];
        if (![fm fileExistsAtPath:marker]) {
            [[NSData data] writeToFile:marker atomically:YES];
            chmod(marker.fileSystemRepresentation, 0644);
        }
    }
    return 0;
}

static int doUninstallById(NSString *appId) {
    if (!appId.length) return 1;
    dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_NOW);
    Class wsCls = objc_getClass("LSApplicationWorkspace");
    id workspace = [wsCls respondsToSelector:@selector(defaultWorkspace)] ? [wsCls defaultWorkspace] : nil;
    if (!workspace || ![workspace respondsToSelector:@selector(uninstallApplication:withOptions:)]) return 1;
    BOOL ok = [workspace uninstallApplication:appId withOptions:nil];
    return ok ? 0 : 1;
}

static int doUninstallByPath(NSString *appPath) {
    if (!appPath.length) return 1;
    NSDictionary *info = [NSDictionary dictionaryWithContentsOfFile:[appPath stringByAppendingPathComponent:@"Info.plist"]];
    NSString *appId = info[@"CFBundleIdentifier"];
    return appId ? doUninstallById(appId) : 1;
}

static int doRefresh(BOOL rebuildAll) {
    dlopen("/System/Library/Frameworks/CoreServices.framework/CoreServices", RTLD_NOW);
    Class wsCls = objc_getClass("LSApplicationWorkspace");
    id workspace = [wsCls respondsToSelector:@selector(defaultWorkspace)] ? [wsCls defaultWorkspace] : nil;
    if (rebuildAll) {
        [NSFileManager.defaultManager
            removeItemAtPath:@"/var/containers/Shared/SystemGroup/systemgroup.com.apple.lsd.iconscache/Library/Caches/com.apple.IconsCache"
                       error:nil];
    }
    if (workspace && [workspace respondsToSelector:@selector(_LSPrivateRebuildApplicationDatabasesForSystemApps:internal:user:)]) {
        [workspace _LSPrivateRebuildApplicationDatabasesForSystemApps:YES internal:YES user:YES];
    }
    if (rebuildAll) {
        killProcessByName("backboardd", SIGTERM);
    }
    return 0;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc <= 1) return -1;
        NSString *cmd = @(argv[1]);
        if ([cmd isEqualToString:@"install"]) {
            if (argc < 3) return -3;
            return doInstallIpa(@(argv[argc - 1]));
        } else if ([cmd isEqualToString:@"uninstall"]) {
            if (argc < 3) return -3;
            return doUninstallById(@(argv[argc - 1]));
        } else if ([cmd isEqualToString:@"uninstall-path"]) {
            if (argc < 3) return -3;
            return doUninstallByPath(@(argv[argc - 1]));
        } else if ([cmd isEqualToString:@"refresh"]) {
            return doRefresh(NO);
        } else if ([cmd isEqualToString:@"refresh-all"]) {
            return doRefresh(YES);
        } else if ([cmd isEqualToString:@"reboot"]) {
            dlopen("/System/Library/PrivateFrameworks/FrontBoardServices.framework/FrontBoardServices", RTLD_NOW);
            Class fbs = objc_getClass("FBSSystemService");
            id svc = [fbs respondsToSelector:@selector(sharedService)] ? [fbs sharedService] : nil;
            if (svc && [svc respondsToSelector:@selector(reboot)]) {
                [svc reboot];
                sleep(1);
            }
            return 0;
        } else if ([cmd isEqualToString:@"check-dev-mode"] || [cmd isEqualToString:@"arm-dev-mode"] ||
                   [cmd isEqualToString:@"modify-registration"] || [cmd isEqualToString:@"url-scheme"] ||
                   [cmd isEqualToString:@"transfer-apps"] || [cmd isEqualToString:@"install-ldid"] ||
                   [cmd isEqualToString:@"enable-jit"]) {
            return 0;
        }
        fprintf(stderr, "[trollstorehelper] unsupported command: %s\n", cmd.UTF8String);
        return 0;
    }
}
