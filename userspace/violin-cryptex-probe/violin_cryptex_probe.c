/*
 * SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 * violin-cryptex-probe — Minimal read-only arm64e verification probe for
 * Wave3.0b/3.0c Cryptex VFS/Overlay & dyld Path Alignment on iPadOS 27 (24A446).
 *
 * Zero PrivateFrameworks, zero CoreFoundation (links only libSystem.B.dylib).
 * Verifies in one shot:
 *   1. sysctlbyname("kern.dyld_flags") has bit 3 (0x8) cleared (post-initproc enabled)
 *   2. /usr/lib/libobjc-trampolines.dylib & /usr/lib/objc/libobjcMsgSend34.dylib -> ENOENT
 *   3. /private/preboot/Cryptexes/OS/usr/lib/{libobjc-trampolines.dylib,objc/libobjcMsgSend34.dylib} -> regular files
 *   4. as_lib (/usr/lib/libviolin27_vcodec.dylib) & /usr/lib/dyld -> intact
 *   5. readdir("/usr/lib") hides libobjc-trampolines.dylib; readdir("/usr/lib/objc") has 0 libobjcMsgSend*.dylib
 *   6. dlopen("/usr/lib/libobjc-trampolines.dylib", RTLD_LAZY) succeeds AND _dyld_get_image_name() +
 *      dladdr(_dyld_get_image_header()) report canonical
 *      "/private/preboot/Cryptexes/OS/usr/lib/libobjc-trampolines.dylib" (never "/usr/lib/libobjc-trampolines.dylib").
 */
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <mach-o/dyld.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/sysctl.h>

static const char *kBanner = "violin-cryptex-probe wave3.0c";
static const char *kHiddenTramp = "/usr/lib/libobjc-trampolines.dylib";
static const char *kHiddenObjc34 = "/usr/lib/objc/libobjcMsgSend34.dylib";
static const char *kCryptexTramp = "/private/preboot/Cryptexes/OS/usr/lib/libobjc-trampolines.dylib";
static const char *kCryptexObjc34 = "/private/preboot/Cryptexes/OS/usr/lib/objc/libobjcMsgSend34.dylib";
static const char *kAsVcodec = "/usr/lib/libviolin27_vcodec.dylib";
static const char *kOsDyld = "/usr/lib/dyld";

int
main(void)
{
	int pass = 0;
	const int total = 10;
	struct stat st;

	printf("BANNER=%s\n", kBanner);

	/* 1. kern.dyld_flags bit 3 == 0 */
	uint64_t dyld_flags = 0;
	size_t flen = sizeof(dyld_flags);
	if (sysctlbyname("kern.dyld_flags", &dyld_flags, &flen, NULL, 0) == 0 && flen == sizeof(dyld_flags)) {
		unsigned bit3 = (unsigned)((dyld_flags >> 3) & 1ULL);
		printf("DYLD_FLAGS=0x%llx BIT3=%u (%s)\n",
		    (unsigned long long)dyld_flags, bit3, bit3 == 0 ? "PASS" : "FAIL");
		if (bit3 == 0) {
			pass++;
		}
	} else {
		printf("DYLD_FLAGS=ERR(errno=%d) (FAIL)\n", errno);
	}

	/* 2. stat("/usr/lib/libobjc-trampolines.dylib") == ENOENT */
	errno = 0;
	if (stat(kHiddenTramp, &st) != 0 && errno == ENOENT) {
		printf("STAT_USRLIB_TRAMP=ENOENT (PASS)\n");
		pass++;
	} else {
		printf("STAT_USRLIB_TRAMP=UNEXPECTED(errno=%d) (FAIL)\n", errno);
	}

	/* 3. stat("/usr/lib/objc/libobjcMsgSend34.dylib") == ENOENT */
	errno = 0;
	if (stat(kHiddenObjc34, &st) != 0 && errno == ENOENT) {
		printf("STAT_USRLIB_OBJC34=ENOENT (PASS)\n");
		pass++;
	} else {
		printf("STAT_USRLIB_OBJC34=UNEXPECTED(errno=%d) (FAIL)\n", errno);
	}

	/* 4. stat("/private/preboot/Cryptexes/OS/usr/lib/libobjc-trampolines.dylib") == 0 */
	if (stat(kCryptexTramp, &st) == 0 && S_ISREG(st.st_mode)) {
		printf("STAT_CRYPTEX_TRAMP=OK(size=%lld) (PASS)\n", (long long)st.st_size);
		pass++;
	} else {
		printf("STAT_CRYPTEX_TRAMP=FAIL(errno=%d)\n", errno);
	}

	/* 5. stat("/private/preboot/Cryptexes/OS/usr/lib/objc/libobjcMsgSend34.dylib") == 0 */
	if (stat(kCryptexObjc34, &st) == 0 && S_ISREG(st.st_mode)) {
		printf("STAT_CRYPTEX_OBJC34=OK(size=%lld) (PASS)\n", (long long)st.st_size);
		pass++;
	} else {
		printf("STAT_CRYPTEX_OBJC34=FAIL(errno=%d)\n", errno);
	}

	/* 6. as_lib + OS:/usr/lib/dyld intact */
	bool as_ok = (stat(kAsVcodec, &st) == 0) && (stat(kOsDyld, &st) == 0);
	printf("STAT_AS_AND_OS_DYLD=%s\n", as_ok ? "OK (PASS)" : "FAIL");
	if (as_ok) {
		pass++;
	}

	/* 7. readdir("/usr/lib") hides libobjc-trampolines.dylib while keeping as_lib & dyld */
	DIR *d_lib = opendir("/usr/lib");
	bool saw_tramp = false, saw_vcodec = false, saw_dyld = false;
	unsigned n_lib = 0;
	if (d_lib != NULL) {
		struct dirent *de;
		while ((de = readdir(d_lib)) != NULL) {
			n_lib++;
			if (strcmp(de->d_name, "libobjc-trampolines.dylib") == 0) saw_tramp = true;
			if (strcmp(de->d_name, "libviolin27_vcodec.dylib") == 0) saw_vcodec = true;
			if (strcmp(de->d_name, "dyld") == 0) saw_dyld = true;
		}
		closedir(d_lib);
	}
	bool rd_lib_ok = (d_lib != NULL) && !saw_tramp && saw_vcodec && saw_dyld;
	printf("READDIR_USRLIB=count:%u,tramp:%u,vcodec:%u,dyld:%u (%s)\n",
	    n_lib, saw_tramp ? 1U : 0U, saw_vcodec ? 1U : 0U, saw_dyld ? 1U : 0U,
	    rd_lib_ok ? "PASS" : "FAIL");
	if (rd_lib_ok) {
		pass++;
	}

	/* 8. readdir("/usr/lib/objc") contains 0 libobjcMsgSend*.dylib entries */
	DIR *d_objc = opendir("/usr/lib/objc");
	unsigned n_msgsend = 0;
	if (d_objc != NULL) {
		struct dirent *de;
		while ((de = readdir(d_objc)) != NULL) {
			if (strncmp(de->d_name, "libobjcMsgSend", 14) == 0) {
				n_msgsend++;
			}
		}
		closedir(d_objc);
	}
	bool rd_objc_ok = (d_objc != NULL) && (n_msgsend == 0);
	printf("READDIR_USRLIB_OBJC=msgsend:%u (%s)\n", n_msgsend, rd_objc_ok ? "PASS" : "FAIL");
	if (rd_objc_ok) {
		pass++;
	}

	/* 9. dlopen("/usr/lib/libobjc-trampolines.dylib", RTLD_LAZY) succeeds via dyld Cryptex fallback */
	void *handle = dlopen(kHiddenTramp, RTLD_LAZY);
	if (handle != NULL) {
		printf("DLOPEN_TRAMP=OK(handle=%p) (PASS)\n", handle);
		pass++;
	} else {
		const char *err = dlerror();
		printf("DLOPEN_TRAMP=FAIL(%s)\n", err ? err : "unknown");
	}

	/* 10. Full _dyld_image_count() + dladdr() scan proves canonical Cryptex path */
	uint32_t img_cnt = _dyld_image_count();
	bool found_cryptex_img = false;
	bool found_raw_usrlib_img = false;
	const char *dladdr_fname = NULL;
	for (uint32_t i = 0; i < img_cnt; i++) {
		const char *nm = _dyld_get_image_name(i);
		if (nm == NULL) {
			continue;
		}
		if (strcmp(nm, kCryptexTramp) == 0) {
			found_cryptex_img = true;
			const struct mach_header *hdr = _dyld_get_image_header(i);
			Dl_info info;
			memset(&info, 0, sizeof(info));
			if (hdr != NULL && dladdr((const void *)hdr, &info) != 0 && info.dli_fname != NULL) {
				dladdr_fname = info.dli_fname;
			}
		} else if (strcmp(nm, kHiddenTramp) == 0) {
			found_raw_usrlib_img = true;
		}
	}
	bool dyld_path_ok = (handle != NULL) && found_cryptex_img && !found_raw_usrlib_img &&
	    (dladdr_fname != NULL && strcmp(dladdr_fname, kCryptexTramp) == 0);
	printf("DYLD_IMAGES=total:%u,cryptex_tramp:%u,raw_usrlib_tramp:%u,dladdr=%s (%s)\n",
	    img_cnt,
	    found_cryptex_img ? 1U : 0U,
	    found_raw_usrlib_img ? 1U : 0U,
	    dladdr_fname ? dladdr_fname : "<none>",
	    dyld_path_ok ? "PASS" : "FAIL");
	if (dyld_path_ok) {
		pass++;
	}

	printf("OVERALL: %s (%d/%d)\n", (pass == total) ? "PASS" : "FAIL", pass, total);
	return (pass == total) ? 0 : 1;
}
