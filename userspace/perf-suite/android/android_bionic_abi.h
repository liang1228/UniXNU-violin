/* SPDX-License-Identifier: MIT */
/* android_bionic_abi.h — Clean zero-glibc-redirection C/POSIX ABI declarations
 * for compiling AArch64 Android Bionic PIE executables via aarch64-linux-gnu-gcc
 * without pulling glibc-only symbols (__isoc23_strtol, __snprintf_chk, _IO_2_1_stdout_).
 */
#ifndef ANDROID_BIONIC_ABI_H
#define ANDROID_BIONIC_ABI_H

#ifndef VIOLIN_ANDROID_BIONIC
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#endif

#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef VIOLIN_ANDROID_BIONIC

/* Exact Linux AArch64 / Android Bionic LP64 ABI constants */
#define CLOCK_MONOTONIC     1
#define CLOCK_MONOTONIC_RAW 4
#define RTLD_LAZY           0x00001
#define RTLD_NOW            0x00002
#define RTLD_LOCAL          0x00000
#define RTLD_GLOBAL         0x00100

struct timespec {
    int64_t tv_sec;
    int64_t tv_nsec;
};

typedef int64_t ssize_t;

extern void *malloc(size_t size);
extern void *calloc(size_t nmemb, size_t size);
extern void free(void *ptr);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *s, int c, size_t n);
extern size_t strlen(const char *s);
extern int strcmp(const char *a, const char *b);
extern int strncmp(const char *a, const char *b, size_t n);
extern long strtol(const char *nptr, char **endptr, int base);
extern void qsort(void *base, size_t nmemb, size_t size, int (*compar)(const void *, const void *));
extern int snprintf(char *str, size_t size, const char *fmt, ...) __attribute__((format(printf, 3, 4)));
extern int vsnprintf(char *str, size_t size, const char *fmt, va_list ap);
extern ssize_t write(int fd, const void *buf, size_t count);
extern int clock_gettime(int clk_id, struct timespec *tp);

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern int dlclose(void *handle);
extern char *dlerror(void);

#else /* Host Linux / POSIX build */

#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#endif /* VIOLIN_ANDROID_BIONIC */

#endif /* ANDROID_BIONIC_ABI_H */
