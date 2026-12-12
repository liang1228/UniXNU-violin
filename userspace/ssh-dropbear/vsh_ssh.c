// SPDX-License-Identifier: BSD-2-Clause-Patent
/*
 * vsh.c — Self-contained POSIX toolbox + mini-shell for Violin iPadOS 27 (arm64e)
 *
 * Usage:
 *   vsh <cmd> [args...]
 *   vsh -c "cmd1; cmd2 && cmd3 > /private/var/tmp/out.txt"
 *
 * Built-ins:
 *   ls, mkdir, cp, mv, rm, ln, chmod, touch, stat, readlink, find, du, df,
 *   cat, head, tail, wc, grep, hexdump, echo, pwd, cd, id, uname, env,
 *   kill, sleep, date, help
 */
#ifndef __APPLE__
#define _GNU_SOURCE
#else
#define _DARWIN_C_SOURCE
#endif

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;

static int dispatch_cmd(int argc, char **argv);

static void mode_str(mode_t m, char out[11])
{
    if (S_ISDIR(m))       out[0] = 'd';
    else if (S_ISLNK(m))  out[0] = 'l';
    else if (S_ISCHR(m))  out[0] = 'c';
    else if (S_ISBLK(m))  out[0] = 'b';
    else if (S_ISFIFO(m)) out[0] = 'p';
    else if (S_ISSOCK(m)) out[0] = 's';
    else                  out[0] = '-';
    out[1] = (m & S_IRUSR) ? 'r' : '-';
    out[2] = (m & S_IWUSR) ? 'w' : '-';
    out[3] = (m & S_IXUSR) ? ((m & S_ISUID) ? 's' : 'x') : ((m & S_ISUID) ? 'S' : '-');
    out[4] = (m & S_IRGRP) ? 'r' : '-';
    out[5] = (m & S_IWGRP) ? 'w' : '-';
    out[6] = (m & S_IXGRP) ? ((m & S_ISGID) ? 's' : 'x') : ((m & S_ISGID) ? 'S' : '-');
    out[7] = (m & S_IROTH) ? 'r' : '-';
    out[8] = (m & S_IWOTH) ? 'w' : '-';
    out[9] = (m & S_IXOTH) ? ((m & S_ISVTX) ? 't' : 'x') : ((m & S_ISVTX) ? 'T' : '-');
    out[10] = '\0';
}

static void fmt_size(uint64_t sz, bool human, char *buf, size_t cap)
{
    if (!human) {
        snprintf(buf, cap, "%10llu", (unsigned long long)sz);
        return;
    }
    const char *units[] = {"B", "K", "M", "G", "T"};
    double v = (double)sz;
    int u = 0;
    while (v >= 1024.0 && u < 4) {
        v /= 1024.0;
        ++u;
    }
    if (u == 0) snprintf(buf, cap, "%6lluB", (unsigned long long)sz);
    else        snprintf(buf, cap, "%6.1f%s", v, units[u]);
}

static int str_cmp_ptr(const void *a, const void *b)
{
    const char *sa = *(const char *const *)a;
    const char *sb = *(const char *const *)b;
    return strcmp(sa, sb);
}

static int ls_print_one(const char *full, const char *name, bool opt_l, bool opt_h)
{
    if (!opt_l) {
        puts(name);
        return 0;
    }
    struct stat st;
    if (lstat(full, &st) != 0) {
        fprintf(stderr, "ls: %s: %s\n", full, strerror(errno));
        return 1;
    }
    char mstr[11];
    mode_str(st.st_mode, mstr);
    char sbuf[32];
    fmt_size((uint64_t)st.st_size, opt_h, sbuf, sizeof(sbuf));
    char tbuf[32] = "0000-00-00 00:00";
    struct tm tm;
    time_t mt = st.st_mtime;
    if (localtime_r(&mt, &tm) != NULL) {
        strftime(tbuf, sizeof(tbuf), "%Y-%m-%d %H:%M", &tm);
    }
    if (S_ISLNK(st.st_mode)) {
        char link[PATH_MAX];
        ssize_t n = readlink(full, link, sizeof(link) - 1);
        if (n >= 0) {
            link[n] = '\0';
            printf("%s %3u %5u %5u %s %s %s -> %s\n",
                   mstr, (unsigned)st.st_nlink, (unsigned)st.st_uid, (unsigned)st.st_gid,
                   sbuf, tbuf, name, link);
            return 0;
        }
    }
    printf("%s %3u %5u %5u %s %s %s\n",
           mstr, (unsigned)st.st_nlink, (unsigned)st.st_uid, (unsigned)st.st_gid,
           sbuf, tbuf, name);
    return 0;
}

static int ls_path(const char *path, bool opt_l, bool opt_a, bool opt_h, bool opt_R, bool header)
{
    struct stat st;
    if (lstat(path, &st) != 0) {
        fprintf(stderr, "ls: %s: %s\n", path, strerror(errno));
        return 1;
    }
    if (!S_ISDIR(st.st_mode)) {
        return ls_print_one(path, path, opt_l, opt_h);
    }
    DIR *d = opendir(path);
    if (!d) {
        fprintf(stderr, "ls: %s: %s\n", path, strerror(errno));
        return 1;
    }
    if (header) {
        printf("%s:\n", path);
    }
    size_t cap = 64, n = 0;
    char **names = malloc(cap * sizeof(char *));
    if (!names) { closedir(d); return 1; }
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (!opt_a && de->d_name[0] == '.') continue;
        if (n == cap) {
            cap *= 2;
            char **tmp = realloc(names, cap * sizeof(char *));
            if (!tmp) break;
            names = tmp;
        }
        names[n++] = strdup(de->d_name);
    }
    closedir(d);
    qsort(names, n, sizeof(char *), str_cmp_ptr);

    int rc = 0;
    char child[PATH_MAX];
    for (size_t i = 0; i < n; ++i) {
        if (strcmp(path, "/") == 0) snprintf(child, sizeof(child), "/%s", names[i]);
        else                        snprintf(child, sizeof(child), "%s/%s", path, names[i]);
        rc |= ls_print_one(child, names[i], opt_l, opt_h);
    }
    if (opt_R) {
        for (size_t i = 0; i < n; ++i) {
            if (strcmp(names[i], ".") == 0 || strcmp(names[i], "..") == 0) continue;
            if (strcmp(path, "/") == 0) snprintf(child, sizeof(child), "/%s", names[i]);
            else                        snprintf(child, sizeof(child), "%s/%s", path, names[i]);
            struct stat cst;
            if (lstat(child, &cst) == 0 && S_ISDIR(cst.st_mode)) {
                putchar('\n');
                rc |= ls_path(child, opt_l, opt_a, opt_h, opt_R, true);
            }
        }
    }
    for (size_t i = 0; i < n; ++i) free(names[i]);
    free(names);
    return rc;
}

static int cmd_ls(int argc, char **argv)
{
    bool opt_l = false, opt_a = false, opt_h = false, opt_R = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-' && argv[i][1] != '\0'; ++i) {
        if (strcmp(argv[i], "--") == 0) { ++i; break; }
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 'l') opt_l = true;
            else if (*p == 'a' || *p == 'A') opt_a = true;
            else if (*p == 'h') opt_h = true;
            else if (*p == 'R') opt_R = true;
            else if (*p == '1') { /* default 1-per-line */ }
        }
    }
    if (i >= argc) {
        return ls_path(".", opt_l, opt_a, opt_h, opt_R, false);
    }
    int rc = 0;
    int count = argc - i;
    for (; i < argc; ++i) {
        rc |= ls_path(argv[i], opt_l, opt_a, opt_h, opt_R, count > 1 || opt_R);
        if (i + 1 < argc) putchar('\n');
    }
    return rc;
}

static int mkdir_p(const char *path, mode_t mode)
{
    char tmp[PATH_MAX];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof(tmp)) { errno = EINVAL; return -1; }
    memcpy(tmp, path, len + 1);
    while (len > 1 && tmp[len - 1] == '/') tmp[--len] = '\0';
    struct stat st;
    for (char *p = tmp + 1; *p; ++p) {
        if (*p == '/') {
            *p = '\0';
            if (stat(tmp, &st) != 0 || !S_ISDIR(st.st_mode)) {
                if (mkdir(tmp, mode) != 0 && errno != EEXIST) return -1;
            }
            *p = '/';
        }
    }
    if (stat(tmp, &st) == 0 && S_ISDIR(st.st_mode)) return 0;
    if (mkdir(tmp, mode) != 0 && errno != EEXIST) return -1;
    return 0;
}

static int cmd_mkdir(int argc, char **argv)
{
    bool opt_p = false;
    mode_t mode = 0755;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        if (strcmp(argv[i], "-p") == 0) opt_p = true;
        else if (strcmp(argv[i], "-m") == 0 && i + 1 < argc) {
            mode = (mode_t)strtoul(argv[++i], NULL, 8);
        }
    }
    if (i >= argc) { fprintf(stderr, "usage: mkdir [-p] [-m mode] dir...\n"); return 1; }
    int rc = 0;
    for (; i < argc; ++i) {
        int r = opt_p ? mkdir_p(argv[i], mode) : mkdir(argv[i], mode);
        if (r != 0) {
            fprintf(stderr, "mkdir: %s: %s\n", argv[i], strerror(errno));
            rc = 1;
        }
    }
    return rc;
}

static int copy_file_single(const char *src, const char *dst)
{
    struct stat st;
    if (lstat(src, &st) != 0) {
        fprintf(stderr, "cp: %s: %s\n", src, strerror(errno));
        return 1;
    }
    if (S_ISLNK(st.st_mode)) {
        char link[PATH_MAX];
        ssize_t n = readlink(src, link, sizeof(link) - 1);
        if (n < 0) { fprintf(stderr, "cp: readlink %s: %s\n", src, strerror(errno)); return 1; }
        link[n] = '\0';
        unlink(dst);
        if (symlink(link, dst) != 0) {
            fprintf(stderr, "cp: symlink %s: %s\n", dst, strerror(errno));
            return 1;
        }
        return 0;
    }
    int in = open(src, O_RDONLY);
    if (in < 0) { fprintf(stderr, "cp: open %s: %s\n", src, strerror(errno)); return 1; }
    int out = open(dst, O_WRONLY | O_CREAT | O_TRUNC, st.st_mode & 07777);
    if (out < 0) {
        fprintf(stderr, "cp: create %s: %s\n", dst, strerror(errno));
        close(in);
        return 1;
    }
    uint8_t buf[65536];
    ssize_t r;
    int rc = 0;
    while ((r = read(in, buf, sizeof(buf))) > 0) {
        ssize_t off = 0;
        while (off < r) {
            ssize_t w = write(out, buf + off, (size_t)(r - off));
            if (w < 0) {
                fprintf(stderr, "cp: write %s: %s\n", dst, strerror(errno));
                rc = 1;
                break;
            }
            off += w;
        }
        if (rc) break;
    }
    if (r < 0) { fprintf(stderr, "cp: read %s: %s\n", src, strerror(errno)); rc = 1; }
    fchmod(out, st.st_mode & 07777);
    close(out);
    close(in);
    return rc;
}

static int copy_recursive(const char *src, const char *dst, bool opt_r)
{
    struct stat st;
    if (lstat(src, &st) != 0) {
        fprintf(stderr, "cp: %s: %s\n", src, strerror(errno));
        return 1;
    }
    if (!S_ISDIR(st.st_mode)) {
        return copy_file_single(src, dst);
    }
    if (!opt_r) {
        fprintf(stderr, "cp: %s is a directory (use -r)\n", src);
        return 1;
    }
    if (mkdir_p(dst, st.st_mode & 07777) != 0) {
        fprintf(stderr, "cp: mkdir %s: %s\n", dst, strerror(errno));
        return 1;
    }
    DIR *d = opendir(src);
    if (!d) { fprintf(stderr, "cp: opendir %s: %s\n", src, strerror(errno)); return 1; }
    struct dirent *de;
    int rc = 0;
    char sbuf[PATH_MAX], dbuf[PATH_MAX];
    while ((de = readdir(d)) != NULL) {
        if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
        snprintf(sbuf, sizeof(sbuf), "%s/%s", src, de->d_name);
        snprintf(dbuf, sizeof(dbuf), "%s/%s", dst, de->d_name);
        rc |= copy_recursive(sbuf, dbuf, true);
    }
    closedir(d);
    return rc;
}

static const char *base_name(const char *p)
{
    const char *s = strrchr(p, '/');
    return s ? s + 1 : p;
}

static int cmd_cp(int argc, char **argv)
{
    bool opt_r = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 'r' || *p == 'R' || *p == 'a') opt_r = true;
        }
    }
    if (argc - i < 2) { fprintf(stderr, "usage: cp [-r] src... dst\n"); return 1; }
    const char *dst = argv[argc - 1];
    struct stat dst_st;
    bool dst_is_dir = (stat(dst, &dst_st) == 0 && S_ISDIR(dst_st.st_mode));
    if (argc - i > 2 && !dst_is_dir) {
        fprintf(stderr, "cp: target '%s' is not a directory\n", dst);
        return 1;
    }
    int rc = 0;
    char target[PATH_MAX];
    for (; i < argc - 1; ++i) {
        if (dst_is_dir) {
            snprintf(target, sizeof(target), "%s/%s", dst, base_name(argv[i]));
            rc |= copy_recursive(argv[i], target, opt_r);
        } else {
            rc |= copy_recursive(argv[i], dst, opt_r);
        }
    }
    return rc;
}

static int rm_recursive(const char *path, bool opt_r, bool opt_f)
{
    struct stat st;
    if (lstat(path, &st) != 0) {
        if (opt_f && errno == ENOENT) return 0;
        fprintf(stderr, "rm: %s: %s\n", path, strerror(errno));
        return 1;
    }
    if (S_ISDIR(st.st_mode)) {
        if (!opt_r) {
            fprintf(stderr, "rm: %s: is a directory\n", path);
            return 1;
        }
        DIR *d = opendir(path);
        if (!d) {
            if (opt_f) return 0;
            fprintf(stderr, "rm: opendir %s: %s\n", path, strerror(errno));
            return 1;
        }
        struct dirent *de;
        int rc = 0;
        char child[PATH_MAX];
        while ((de = readdir(d)) != NULL) {
            if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
            snprintf(child, sizeof(child), "%s/%s", path, de->d_name);
            rc |= rm_recursive(child, true, opt_f);
        }
        closedir(d);
        if (rmdir(path) != 0) {
            fprintf(stderr, "rm: rmdir %s: %s\n", path, strerror(errno));
            return 1;
        }
        return rc;
    }
    if (unlink(path) != 0) {
        if (opt_f && errno == ENOENT) return 0;
        fprintf(stderr, "rm: %s: %s\n", path, strerror(errno));
        return 1;
    }
    return 0;
}

static int cmd_rm(int argc, char **argv)
{
    bool opt_r = false, opt_f = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 'r' || *p == 'R') opt_r = true;
            else if (*p == 'f') opt_f = true;
        }
    }
    if (i >= argc) {
        if (opt_f) return 0;
        fprintf(stderr, "usage: rm [-rf] path...\n");
        return 1;
    }
    int rc = 0;
    for (; i < argc; ++i) rc |= rm_recursive(argv[i], opt_r, opt_f);
    return rc;
}

static int cmd_mv(int argc, char **argv)
{
    int i = 1;
    while (i < argc && argv[i][0] == '-') ++i;
    if (argc - i < 2) { fprintf(stderr, "usage: mv src... dst\n"); return 1; }
    const char *dst = argv[argc - 1];
    struct stat dst_st;
    bool dst_is_dir = (stat(dst, &dst_st) == 0 && S_ISDIR(dst_st.st_mode));
    int rc = 0;
    char target[PATH_MAX];
    for (; i < argc - 1; ++i) {
        const char *t = dst;
        if (dst_is_dir) {
            snprintf(target, sizeof(target), "%s/%s", dst, base_name(argv[i]));
            t = target;
        }
        if (rename(argv[i], t) != 0) {
            if (errno == EXDEV) {
                if (copy_recursive(argv[i], t, true) == 0) {
                    rc |= rm_recursive(argv[i], true, true);
                } else {
                    rc = 1;
                }
            } else {
                fprintf(stderr, "mv: %s -> %s: %s\n", argv[i], t, strerror(errno));
                rc = 1;
            }
        }
    }
    return rc;
}

static int cmd_ln(int argc, char **argv)
{
    bool opt_s = false, opt_f = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 's') opt_s = true;
            else if (*p == 'f') opt_f = true;
        }
    }
    if (argc - i != 2) { fprintf(stderr, "usage: ln [-sf] target link_name\n"); return 1; }
    if (opt_f) unlink(argv[i + 1]);
    int r = opt_s ? symlink(argv[i], argv[i + 1]) : link(argv[i], argv[i + 1]);
    if (r != 0) { fprintf(stderr, "ln: %s\n", strerror(errno)); return 1; }
    return 0;
}

static int cmd_chmod(int argc, char **argv)
{
    if (argc < 3) { fprintf(stderr, "usage: chmod <octal> path...\n"); return 1; }
    char *end = NULL;
    unsigned long mode = strtoul(argv[1], &end, 8);
    if (!end || *end != '\0') {
        fprintf(stderr, "chmod: octal mode required (e.g. 0755)\n");
        return 1;
    }
    int rc = 0;
    for (int i = 2; i < argc; ++i) {
        if (chmod(argv[i], (mode_t)mode) != 0) {
            fprintf(stderr, "chmod: %s: %s\n", argv[i], strerror(errno));
            rc = 1;
        }
    }
    return rc;
}

static int cmd_touch(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: touch file...\n"); return 1; }
    int rc = 0;
    for (int i = 1; i < argc; ++i) {
        int fd = open(argv[i], O_WRONLY | O_CREAT, 0644);
        if (fd < 0) { fprintf(stderr, "touch: %s: %s\n", argv[i], strerror(errno)); rc = 1; continue; }
        close(fd);
        (void)utimensat(AT_FDCWD, argv[i], NULL, 0);
    }
    return rc;
}

static int cmd_stat(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: stat path...\n"); return 1; }
    int rc = 0;
    for (int i = 1; i < argc; ++i) {
        struct stat st;
        if (lstat(argv[i], &st) != 0) {
            fprintf(stderr, "stat: %s: %s\n", argv[i], strerror(errno));
            rc = 1;
            continue;
        }
        char mstr[11];
        mode_str(st.st_mode, mstr);
        printf("%s: mode=%s(0%04o) size=%llu uid=%u gid=%u nlink=%u mtime=%lld\n",
               argv[i], mstr, (unsigned)(st.st_mode & 07777),
               (unsigned long long)st.st_size, (unsigned)st.st_uid, (unsigned)st.st_gid,
               (unsigned)st.st_nlink, (long long)st.st_mtime);
    }
    return rc;
}

static int cmd_readlink(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: readlink path\n"); return 1; }
    char buf[PATH_MAX];
    ssize_t n = readlink(argv[1], buf, sizeof(buf) - 1);
    if (n < 0) { fprintf(stderr, "readlink: %s: %s\n", argv[1], strerror(errno)); return 1; }
    buf[n] = '\0';
    puts(buf);
    return 0;
}

static bool glob_match(const char *pat, const char *str)
{
    while (*pat) {
        if (*pat == '*') {
            while (*pat == '*') ++pat;
            if (!*pat) return true;
            for (; *str; ++str) {
                if (glob_match(pat, str)) return true;
            }
            return false;
        }
        if (*pat == '?') {
            if (!*str) return false;
            ++pat; ++str;
        } else {
            if (*pat != *str) return false;
            ++pat; ++str;
        }
    }
    return *str == '\0';
}

static void find_walk(const char *path, const char *name_pat, int maxdepth, int depth)
{
    if (!name_pat || glob_match(name_pat, base_name(path))) {
        puts(path);
    }
    if (maxdepth >= 0 && depth >= maxdepth) return;
    struct stat st;
    if (lstat(path, &st) != 0 || !S_ISDIR(st.st_mode)) return;
    DIR *d = opendir(path);
    if (!d) return;
    struct dirent *de;
    char child[PATH_MAX];
    while ((de = readdir(d)) != NULL) {
        if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
        if (strcmp(path, "/") == 0) snprintf(child, sizeof(child), "/%s", de->d_name);
        else                        snprintf(child, sizeof(child), "%s/%s", path, de->d_name);
        find_walk(child, name_pat, maxdepth, depth + 1);
    }
    closedir(d);
}

static int cmd_find(int argc, char **argv)
{
    const char *root = ".";
    const char *name_pat = NULL;
    int maxdepth = -1;
    int i = 1;
    if (i < argc && argv[i][0] != '-') root = argv[i++];
    for (; i < argc; ++i) {
        if (strcmp(argv[i], "-name") == 0 && i + 1 < argc) name_pat = argv[++i];
        else if (strcmp(argv[i], "-maxdepth") == 0 && i + 1 < argc) maxdepth = atoi(argv[++i]);
    }
    find_walk(root, name_pat, maxdepth, 0);
    return 0;
}

static uint64_t du_walk(const char *path)
{
    struct stat st;
    if (lstat(path, &st) != 0) return 0;
    uint64_t total = (uint64_t)st.st_blocks * 512ULL;
    if (!S_ISDIR(st.st_mode)) return total;
    DIR *d = opendir(path);
    if (!d) return total;
    struct dirent *de;
    char child[PATH_MAX];
    while ((de = readdir(d)) != NULL) {
        if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
        snprintf(child, sizeof(child), "%s/%s", path, de->d_name);
        total += du_walk(child);
    }
    closedir(d);
    return total;
}

static int cmd_du(int argc, char **argv)
{
    bool opt_h = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 'h') opt_h = true;
        }
    }
    if (i >= argc) {
        char sbuf[32];
        fmt_size(du_walk("."), opt_h, sbuf, sizeof(sbuf));
        printf("%s\t.\n", sbuf);
        return 0;
    }
    for (; i < argc; ++i) {
        char sbuf[32];
        fmt_size(du_walk(argv[i]), opt_h, sbuf, sizeof(sbuf));
        printf("%s\t%s\n", sbuf, argv[i]);
    }
    return 0;
}

static int cmd_df(int argc, char **argv)
{
    const char *path = (argc >= 2 && argv[argc - 1][0] != '-') ? argv[argc - 1] : "/";
    struct statvfs v;
    if (statvfs(path, &v) != 0) {
        fprintf(stderr, "df: %s: %s\n", path, strerror(errno));
        return 1;
    }
    uint64_t fr = v.f_frsize ? (uint64_t)v.f_frsize : (uint64_t)v.f_bsize;
    uint64_t total = (uint64_t)v.f_blocks * fr;
    uint64_t avail = (uint64_t)v.f_bavail * fr;
    uint64_t used  = total - ((uint64_t)v.f_bfree * fr);
    char t1[32], t2[32], t3[32];
    fmt_size(total, true, t1, sizeof(t1));
    fmt_size(used,  true, t2, sizeof(t2));
    fmt_size(avail, true, t3, sizeof(t3));
    printf("Path: %s\nTotal: %s  Used: %s  Avail: %s\n", path, t1, t2, t3);
    return 0;
}

static int cmd_cat(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: cat file...\n"); return 1; }
    int rc = 0;
    uint8_t buf[32768];
    for (int i = 1; i < argc; ++i) {
        int fd = open(argv[i], O_RDONLY);
        if (fd < 0) { fprintf(stderr, "cat: %s: %s\n", argv[i], strerror(errno)); rc = 1; continue; }
        ssize_t r;
        while ((r = read(fd, buf, sizeof(buf))) > 0) {
            (void)fwrite(buf, 1, (size_t)r, stdout);
        }
        close(fd);
    }
    return rc;
}

static int cmd_head(int argc, char **argv)
{
    int limit = 10;
    int i = 1;
    if (i + 1 < argc && strcmp(argv[i], "-n") == 0) { limit = atoi(argv[i + 1]); i += 2; }
    if (i >= argc) { fprintf(stderr, "usage: head [-n N] file\n"); return 1; }
    FILE *f = fopen(argv[i], "r");
    if (!f) { fprintf(stderr, "head: %s: %s\n", argv[i], strerror(errno)); return 1; }
    char line[4096];
    int n = 0;
    while (n < limit && fgets(line, sizeof(line), f)) {
        fputs(line, stdout);
        ++n;
    }
    fclose(f);
    return 0;
}

static int cmd_tail(int argc, char **argv)
{
    int limit = 10;
    int i = 1;
    if (i + 1 < argc && strcmp(argv[i], "-n") == 0) { limit = atoi(argv[i + 1]); i += 2; }
    if (i >= argc || limit <= 0) { fprintf(stderr, "usage: tail [-n N] file\n"); return 1; }
    FILE *f = fopen(argv[i], "r");
    if (!f) { fprintf(stderr, "tail: %s: %s\n", argv[i], strerror(errno)); return 1; }
    char **ring = calloc((size_t)limit, sizeof(char *));
    if (!ring) { fclose(f); return 1; }
    char line[4096];
    size_t idx = 0, total = 0;
    while (fgets(line, sizeof(line), f)) {
        free(ring[idx]);
        ring[idx] = strdup(line);
        idx = (idx + 1) % (size_t)limit;
        ++total;
    }
    fclose(f);
    size_t start = (total > (size_t)limit) ? idx : 0;
    size_t count = (total > (size_t)limit) ? (size_t)limit : total;
    for (size_t k = 0; k < count; ++k) {
        char *s = ring[(start + k) % (size_t)limit];
        if (s) fputs(s, stdout);
    }
    for (int k = 0; k < limit; ++k) free(ring[k]);
    free(ring);
    return 0;
}

static int cmd_wc(int argc, char **argv)
{
    int i = 1;
    while (i < argc && argv[i][0] == '-') ++i;
    if (i >= argc) { fprintf(stderr, "usage: wc file...\n"); return 1; }
    int rc = 0;
    for (; i < argc; ++i) {
        FILE *f = fopen(argv[i], "rb");
        if (!f) { fprintf(stderr, "wc: %s: %s\n", argv[i], strerror(errno)); rc = 1; continue; }
        uint64_t lines = 0, words = 0, bytes = 0;
        bool in_w = false;
        int c;
        while ((c = fgetc(f)) != EOF) {
            ++bytes;
            if (c == '\n') ++lines;
            if (isspace(c)) in_w = false;
            else if (!in_w) { in_w = true; ++words; }
        }
        fclose(f);
        printf("%8llu %8llu %8llu %s\n",
               (unsigned long long)lines, (unsigned long long)words,
               (unsigned long long)bytes, argv[i]);
    }
    return rc;
}

static bool contains_str(const char *hay, const char *needle, bool icase)
{
    if (!icase) return strstr(hay, needle) != NULL;
    size_t nlen = strlen(needle);
    if (nlen == 0) return true;
    for (const char *p = hay; *p; ++p) {
        size_t k = 0;
        while (k < nlen && p[k] && tolower((unsigned char)p[k]) == tolower((unsigned char)needle[k])) ++k;
        if (k == nlen) return true;
    }
    return false;
}

static int cmd_grep(int argc, char **argv)
{
    bool icase = false, show_num = false;
    int i = 1;
    for (; i < argc && argv[i][0] == '-'; ++i) {
        for (const char *p = argv[i] + 1; *p; ++p) {
            if (*p == 'i') icase = true;
            else if (*p == 'n') show_num = true;
        }
    }
    if (argc - i < 2) { fprintf(stderr, "usage: grep [-in] pattern file...\n"); return 1; }
    const char *pat = argv[i++];
    bool multi = (argc - i > 1);
    bool found = false;
    char line[4096];
    for (; i < argc; ++i) {
        FILE *f = fopen(argv[i], "r");
        if (!f) { fprintf(stderr, "grep: %s: %s\n", argv[i], strerror(errno)); continue; }
        unsigned long lno = 0;
        while (fgets(line, sizeof(line), f)) {
            ++lno;
            if (contains_str(line, pat, icase)) {
                found = true;
                if (multi) printf("%s:", argv[i]);
                if (show_num) printf("%lu:", lno);
                fputs(line, stdout);
            }
        }
        fclose(f);
    }
    return found ? 0 : 1;
}

static int cmd_hexdump(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: hexdump file [max_bytes]\n"); return 1; }
    size_t max_bytes = (argc >= 3) ? (size_t)strtoull(argv[2], NULL, 0) : 256;
    FILE *f = fopen(argv[1], "rb");
    if (!f) { fprintf(stderr, "hexdump: %s: %s\n", argv[1], strerror(errno)); return 1; }
    uint8_t row[16];
    size_t off = 0;
    while (off < max_bytes) {
        size_t want = (max_bytes - off < 16) ? (max_bytes - off) : 16;
        size_t n = fread(row, 1, want, f);
        if (n == 0) break;
        printf("%08zx  ", off);
        for (size_t j = 0; j < 16; ++j) {
            if (j < n) printf("%02x ", row[j]);
            else       printf("   ");
        }
        printf(" |");
        for (size_t j = 0; j < n; ++j) {
            putchar((row[j] >= 0x20 && row[j] <= 0x7E) ? (char)row[j] : '.');
        }
        puts("|");
        off += n;
    }
    fclose(f);
    return 0;
}

static int cmd_echo(int argc, char **argv)
{
    bool nl = true;
    int i = 1;
    if (i < argc && strcmp(argv[i], "-n") == 0) { nl = false; ++i; }
    for (; i < argc; ++i) {
        fputs(argv[i], stdout);
        if (i + 1 < argc) putchar(' ');
    }
    if (nl) putchar('\n');
    return 0;
}

static int cmd_pwd(void)
{
    char buf[PATH_MAX];
    if (!getcwd(buf, sizeof(buf))) { perror("pwd"); return 1; }
    puts(buf);
    return 0;
}

static int cmd_id(void)
{
    printf("uid=%u euid=%u gid=%u egid=%u\n",
           (unsigned)getuid(), (unsigned)geteuid(),
           (unsigned)getgid(), (unsigned)getegid());
    return 0;
}

static int cmd_uname(int argc, char **argv)
{
    struct utsname u;
    if (uname(&u) != 0) { perror("uname"); return 1; }
    if (argc >= 2 && strcmp(argv[1], "-a") == 0) {
        printf("%s %s %s %s %s\n", u.sysname, u.nodename, u.release, u.version, u.machine);
    } else if (argc >= 2 && strcmp(argv[1], "-r") == 0) {
        puts(u.release);
    } else if (argc >= 2 && strcmp(argv[1], "-m") == 0) {
        puts(u.machine);
    } else {
        printf("%s %s %s\n", u.sysname, u.release, u.machine);
    }
    return 0;
}

static int cmd_env(void)
{
    for (char **e = environ; e && *e; ++e) puts(*e);
    return 0;
}

static int cmd_kill(int argc, char **argv)
{
    int sig = SIGTERM;
    int i = 1;
    if (i < argc && argv[i][0] == '-') {
        const char *s = argv[i] + 1;
        if (strcmp(s, "9") == 0 || strcmp(s, "KILL") == 0) sig = SIGKILL;
        else if (strcmp(s, "TERM") == 0 || strcmp(s, "15") == 0) sig = SIGTERM;
        else if (strcmp(s, "HUP") == 0 || strcmp(s, "1") == 0) sig = SIGHUP;
        else sig = atoi(s);
        ++i;
    }
    if (i >= argc) { fprintf(stderr, "usage: kill [-9|-TERM] pid...\n"); return 1; }
    int rc = 0;
    for (; i < argc; ++i) {
        pid_t pid = (pid_t)atoi(argv[i]);
        if (kill(pid, sig) != 0) { fprintf(stderr, "kill %d: %s\n", (int)pid, strerror(errno)); rc = 1; }
    }
    return rc;
}

static int cmd_sleep(int argc, char **argv)
{
    if (argc < 2) return 1;
    double sec = strtod(argv[1], NULL);
    if (sec > 0.0) usleep((useconds_t)(sec * 1000000.0));
    return 0;
}

static int cmd_date(void)
{
    time_t now = time(NULL);
    struct tm tm;
    char buf[64];
    localtime_r(&now, &tm);
    strftime(buf, sizeof(buf), "%Y-%m-%d %H:%M:%S %Z", &tm);
    puts(buf);
    return 0;
}

static int run_external(char **argv)
{
    pid_t pid = 0;
    int rc = posix_spawn(&pid, argv[0], NULL, NULL, argv, environ);
    if (rc != 0) {
        fprintf(stderr, "vsh: %s: %s\n", argv[0], strerror(rc));
        return 127;
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 1;
}

static int cmd_help(void)
{
    puts("vsh — Violin POSIX toolbox & mini-shell");
    puts("Usage: vsh <cmd> [args...]  |  vsh -c \"cmd1; cmd2 && cmd3 > out\"");
    puts("Built-ins: ls mkdir cp mv rm ln chmod touch stat readlink find du df");
    puts("           cat head tail wc grep hexdump echo pwd cd id uname env export unset kill sleep date scp exit help");
    return 0;
}

static int dispatch_cmd(int argc, char **argv)
{
    if (argc <= 0 || !argv[0]) return 0;
    const char *c = argv[0];
    if (strcmp(c, "ls") == 0)       return cmd_ls(argc, argv);
    if (strcmp(c, "mkdir") == 0)    return cmd_mkdir(argc, argv);
    if (strcmp(c, "cp") == 0)       return cmd_cp(argc, argv);
    if (strcmp(c, "mv") == 0)       return cmd_mv(argc, argv);
    if (strcmp(c, "rm") == 0)       return cmd_rm(argc, argv);
    if (strcmp(c, "ln") == 0)       return cmd_ln(argc, argv);
    if (strcmp(c, "chmod") == 0)    return cmd_chmod(argc, argv);
    if (strcmp(c, "touch") == 0)    return cmd_touch(argc, argv);
    if (strcmp(c, "stat") == 0)     return cmd_stat(argc, argv);
    if (strcmp(c, "readlink") == 0) return cmd_readlink(argc, argv);
    if (strcmp(c, "find") == 0)     return cmd_find(argc, argv);
    if (strcmp(c, "du") == 0)       return cmd_du(argc, argv);
    if (strcmp(c, "df") == 0)       return cmd_df(argc, argv);
    if (strcmp(c, "cat") == 0)      return cmd_cat(argc, argv);
    if (strcmp(c, "head") == 0)     return cmd_head(argc, argv);
    if (strcmp(c, "tail") == 0)     return cmd_tail(argc, argv);
    if (strcmp(c, "wc") == 0)       return cmd_wc(argc, argv);
    if (strcmp(c, "grep") == 0)     return cmd_grep(argc, argv);
    if (strcmp(c, "hexdump") == 0)  return cmd_hexdump(argc, argv);
    if (strcmp(c, "echo") == 0)     return cmd_echo(argc, argv);
    if (strcmp(c, "pwd") == 0)      return cmd_pwd();
    if (strcmp(c, "cd") == 0) {
        const char *d = (argc >= 2) ? argv[1] : "/";
        if (chdir(d) != 0) { fprintf(stderr, "cd: %s: %s\n", d, strerror(errno)); return 1; }
        return 0;
    }
    if (strcmp(c, "id") == 0)       return cmd_id();
    if (strcmp(c, "uname") == 0)    return cmd_uname(argc, argv);
    if (strcmp(c, "env") == 0)      return cmd_env();
    if (strcmp(c, "kill") == 0)     return cmd_kill(argc, argv);
    if (strcmp(c, "sleep") == 0)    return cmd_sleep(argc, argv);
    if (strcmp(c, "date") == 0)     return cmd_date();
    if (strcmp(c, "export") == 0) {
        if (argc < 2) return cmd_env();
        for (int i = 1; i < argc; ++i) {
            char *eq = strchr(argv[i], '=');
            if (eq) {
                size_t klen = (size_t)(eq - argv[i]);
                char *k = malloc(klen + 1);
                if (k) { memcpy(k, argv[i], klen); k[klen] = '\0'; setenv(k, eq + 1, 1); free(k); }
            }
        }
        return 0;
    }
    if (strcmp(c, "unset") == 0) {
        for (int i = 1; i < argc; ++i) unsetenv(argv[i]);
        return 0;
    }
    if (strcmp(c, "exit") == 0 || strcmp(c, "quit") == 0) {
        int code = (argc >= 2) ? atoi(argv[1]) : 0;
        _exit(code);
    }
    if (strcmp(c, "scp") == 0) {
        argv[0] = (char *)"scp";
        pid_t pid = 0;
        int rc = posix_spawn(&pid, "/usr/libexec/dropbear", NULL, NULL, argv, environ);
        if (rc != 0) { fprintf(stderr, "scp: spawn failed: %s\n", strerror(rc)); return 127; }
        int st = 0;
        while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {}
        return WIFEXITED(st) ? WEXITSTATUS(st) : 1;
    }
    if (strcmp(c, "help") == 0)     return cmd_help();
    return run_external(argv);
}

/* Simple -c script runner supporting ;, &&, ||, quotes, and > / >> redirection */
static int run_single_segment(const char *seg)
{
    char *buf = strdup(seg);
    if (!buf) return 1;
    char *argv[128];
    int argc = 0;
    const char *redir_path = NULL;
    bool redir_append = false;

    char *p = buf;
    while (*p && isspace((unsigned char)*p)) ++p;
    if (*p == '#' || *p == '\0') { free(buf); return 0; }
    while (*p) {
        while (*p && isspace((unsigned char)*p)) ++p;
        if (!*p) break;
        if (*p == '>') {
            bool app = (p[1] == '>');
            p += app ? 2 : 1;
            while (*p && isspace((unsigned char)*p)) ++p;
            char *start = p;
            char *w = p;
            while (*p && !isspace((unsigned char)*p)) {
                if (*p == '\'' || *p == '"') {
                    char q = *p++;
                    while (*p && *p != q) *w++ = *p++;
                    if (*p == q) ++p;
                } else {
                    *w++ = *p++;
                }
            }
            if (*p) *p++ = '\0';
            *w = '\0';
            redir_path = start;
            redir_append = app;
            continue;
        }
        if (argc >= 127) break;
        char *start = p;
        char *w = p;
        while (*p && !isspace((unsigned char)*p) && *p != '>') {
            if (*p == '\'' || *p == '"') {
                char q = *p++;
                while (*p && *p != q) *w++ = *p++;
                if (*p == q) ++p;
            } else if (*p == '\\' && p[1]) {
                ++p;
                *w++ = *p++;
            } else {
                *w++ = *p++;
            }
        }
        char saved = *p;
        *w = '\0';
        argv[argc++] = start;
        if (saved == '>') { /* keep pointing at '>' */ }
        else if (saved != '\0') ++p;
    }
    argv[argc] = NULL;

    int rc = 0;
    if (argc > 0) {
        int saved_out = -1;
        if (redir_path) {
            fflush(stdout);
            saved_out = dup(STDOUT_FILENO);
            int flags = O_WRONLY | O_CREAT | (redir_append ? O_APPEND : O_TRUNC);
            int fd = open(redir_path, flags, 0644);
            if (fd < 0) {
                fprintf(stderr, "vsh: %s: %s\n", redir_path, strerror(errno));
                if (saved_out >= 0) close(saved_out);
                free(buf);
                return 1;
            }
            dup2(fd, STDOUT_FILENO);
            close(fd);
        }
        rc = dispatch_cmd(argc, argv);
        fflush(stdout);
        if (saved_out >= 0) {
            dup2(saved_out, STDOUT_FILENO);
            close(saved_out);
        }
    }
    free(buf);
    return rc;
}

static int run_script(const char *script)
{
    int last_rc = 0;
    const char *p = script;
    int next_cond = 0; /* 0 = always, 1 = &&, 2 = || */
    while (*p) {
        const char *start = p;
        char quote = 0;
        int op = 0;
        while (*p) {
            if (quote) {
                if (*p == quote) quote = 0;
                ++p;
                continue;
            }
            if (*p == '\'' || *p == '"') { quote = *p++; continue; }
            if (*p == ';' || *p == '\n') { op = 0; break; }
            if (*p == '&' && p[1] == '&') { op = 1; break; }
            if (*p == '|' && p[1] == '|') { op = 2; break; }
            ++p;
        }
        size_t len = (size_t)(p - start);
        char *seg = malloc(len + 1);
        if (!seg) return 1;
        memcpy(seg, start, len);
        seg[len] = '\0';

        bool should_run = (next_cond == 0) ||
                          (next_cond == 1 && last_rc == 0) ||
                          (next_cond == 2 && last_rc != 0);
        if (should_run) {
            last_rc = run_single_segment(seg);
        }
        free(seg);

        if (!*p) break;
        next_cond = op;
        p += (op == 0) ? 1 : 2;
    }
    return last_rc;
}

static bool is_builtin_applet(const char *c)
{
    static const char *const kApplets[] = {
        "ls", "mkdir", "cp", "mv", "rm", "ln", "chmod", "touch", "stat",
        "readlink", "find", "du", "df", "cat", "head", "tail", "wc",
        "grep", "hexdump", "echo", "pwd", "id", "uname", "env",
        "kill", "sleep", "date", NULL
    };
    for (int i = 0; kApplets[i]; ++i) {
        if (strcmp(c, kApplets[i]) == 0) return true;
    }
    return false;
}

static int run_repl(void)
{
    bool tty = isatty(STDIN_FILENO) != 0;
    if (tty) {
        puts("Violin iPadOS 27 vsh (Dropbear SSH) — type 'help' or 'exit'");
        fflush(stdout);
    }
    char line[4096];
    int last_rc = 0;
    for (;;) {
        if (tty) {
            char cwd[PATH_MAX];
            if (getcwd(cwd, sizeof(cwd)) == NULL) snprintf(cwd, sizeof(cwd), "?");
            printf("violin:%s# ", cwd);
            fflush(stdout);
        }
        if (fgets(line, sizeof(line), stdin) == NULL) {
            if (tty) putchar('\n');
            break;
        }
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) line[--len] = '\0';
        if (len == 0) continue;
        last_rc = run_script(line);
    }
    return last_rc;
}

int main(int argc, char **argv)
{
    const char *prog = base_name(argv[0]);
    bool is_login = (prog[0] == '-');
    const char *base = is_login ? (prog + 1) : prog;
    if (strncmp(base, "vsh", 3) != 0 && strcmp(base, "sh") != 0) {
        return dispatch_cmd(argc, argv);
    }
    if (argc < 2 || (argc == 2 && (strcmp(argv[1], "-l") == 0 || strcmp(argv[1], "-i") == 0))) {
        return run_repl();
    }
    if (strcmp(argv[1], "-c") == 0) {
        if (argc < 3) { fprintf(stderr, "usage: vsh -c <script>\n"); return 1; }
        return run_script(argv[2]);
    }
    return dispatch_cmd(argc - 1, argv + 1);
}
