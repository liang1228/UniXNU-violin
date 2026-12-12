/* SPDX-License-Identifier: BSD-2-Clause-Patent
 * violin-hotd: High-speed USB-C Dual-CDC debug, file transfer, os_log, remote exec,
 * and 16-way multiplexed TCP tunnel daemon for Xiaomi Pad 7S Pro (violin / iPadOS 27).
 *
 * Talks binary HOT1/HOTR protocol over /dev/violin-usb (DWC_usb31 Port 1, 32 KiB Bulk TRBs).
 * Compiles both for arm64e-apple-ios27.0 AND host Linux (-DHOTD_HOST_TEST) for loopback TDD.
 */
#ifdef HOTD_HOST_TEST
#define _POSIX_C_SOURCE 200809L
#else
#define _DARWIN_C_SOURCE 1
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef HOTD_HOST_TEST
#include <mach/mach.h>
#include <mach/task_policy.h>
#include <pthread.h>
#include <pthread/qos.h>
#include <sys/sysctl.h>
#endif

#include "XringHotdProtoCore.h"

extern char **environ;

#define VIOLIN_HOTD_DEFAULT_DEV "/dev/violin-usb"
#define HOTD_RX_BUF_CAP         65536u
#define HOTD_TUN_WAIT_MAX_MS    250u
#define HOTD_TUN_TX_FLAG_EOF    (1u << 0)
#define HOTD_TUN_CLOSE_SHUT_WR  (1u << 0)

static volatile sig_atomic_t g_stop = 0;
static time_t g_start_time = 0;
static const char *g_dev_path = VIOLIN_HOTD_DEFAULT_DEV;
static uint8_t g_req_buf[XR_HOTD_MAX_PAYLOAD + 32u];
static uint8_t g_rep_buf[XR_HOTD_MAX_PAYLOAD + 32u];

static void on_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

static uint64_t monotonic_ms(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0) {
        return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
    }
    return 0ULL;
}

static void sleep_us(uint32_t us)
{
    if (us == 0u || g_stop) return;
    struct timespec ts;
    ts.tv_sec = (time_t)(us / 1000000u);
    ts.tv_nsec = (long)((us % 1000000u) * 1000u);
    (void)nanosleep(&ts, NULL);
}

#ifndef HOTD_HOST_TEST
static void configure_interactive_qos(void)
{
    (void)setpriority(PRIO_DARWIN_PROCESS, 0, 0);
    (void)setpriority(PRIO_DARWIN_THREAD, 0, 0);
    struct task_qos_policy qos;
    qos.task_latency_qos_tier = LATENCY_QOS_TIER_0;
    qos.task_throughput_qos_tier = THROUGHPUT_QOS_TIER_0;
    (void)task_policy_set(mach_task_self(), TASK_BASE_QOS_POLICY,
                          (task_policy_t)&qos, TASK_QOS_POLICY_COUNT);
    (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
}
#endif

static int write_exact(int fd, const uint8_t *buf, size_t n)
{
    size_t off = 0u;
    uint32_t backoff = 1000u;
    uint32_t zero_tries = 0u;
    while (off < n) {
        if (g_stop) return -1;
        ssize_t w = write(fd, buf + off, n - off);
        if (w > 0) {
            off += (size_t)w;
            backoff = 1000u;
            zero_tries = 0u;
        } else if (w == 0) {
            if (++zero_tries >= 16u) return -1;
            sleep_us(backoff);
            if (backoff < 50000u) backoff *= 2u;
        } else if (errno == EINTR) {
            continue;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            sleep_us(backoff);
            if (backoff < 50000u) backoff *= 2u;
        } else {
            return -1;
        }
    }
    return 0;
}

static int send_reply(int fd, uint32_t seq, uint32_t status, const void *payload, uint32_t len)
{
    uint8_t hdr[XR_HOTD_HDR_BYTES];
    hdr[0] = 'H'; hdr[1] = 'O'; hdr[2] = 'T'; hdr[3] = 'R';
    xr_hotd_put_le32(hdr + 4u, status);
    xr_hotd_put_le32(hdr + 8u, seq);
    xr_hotd_put_le32(hdr + 12u, len);
    xr_hotd_put_le32(hdr + 16u, (len > 0u && payload != NULL) ? xr_hotd_crc32((const uint8_t *)payload, len) : 0u);
    if (len == 0u) {
        return write_exact(fd, hdr, sizeof(hdr));
    }
    const uint8_t *b0 = hdr;
    const uint8_t *b1 = (const uint8_t *)payload;
    size_t o0 = 0u, o1 = 0u;
    uint32_t backoff = 1000u;
    uint32_t zero_tries = 0u;
    while (o0 < sizeof(hdr) || o1 < len) {
        if (g_stop) return -1;
        struct iovec iov[2];
        int cnt = 0;
        if (o0 < sizeof(hdr)) {
            iov[cnt].iov_base = (void *)(uintptr_t)(b0 + o0);
            iov[cnt].iov_len = sizeof(hdr) - o0;
            cnt++;
        }
        if (o1 < len) {
            iov[cnt].iov_base = (void *)(uintptr_t)(b1 + o1);
            iov[cnt].iov_len = len - o1;
            cnt++;
        }
        ssize_t w = writev(fd, iov, cnt);
        if (w > 0) {
            size_t rem = (size_t)w;
            if (o0 < sizeof(hdr)) {
                size_t a0 = sizeof(hdr) - o0;
                size_t t0 = (rem < a0) ? rem : a0;
                o0 += t0; rem -= t0;
            }
            if (rem > 0u && o1 < len) {
                size_t a1 = len - o1;
                size_t t1 = (rem < a1) ? rem : a1;
                o1 += t1;
            }
            backoff = 1000u;
            zero_tries = 0u;
        } else if (w == 0) {
            if (++zero_tries >= 16u) return -1;
            sleep_us(backoff);
            if (backoff < 50000u) backoff *= 2u;
        } else if (errno == EINTR) {
            continue;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            sleep_us(backoff);
            if (backoff < 50000u) backoff *= 2u;
        } else {
            return -1;
        }
    }
    return 0;
}

static int send_text(int fd, uint32_t seq, uint32_t status, const char *fmt, ...)
{
    char buf[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n < 0) n = 0;
    if ((size_t)n >= sizeof(buf)) n = (int)(sizeof(buf) - 1u);
    return send_reply(fd, seq, status, buf, (uint32_t)n);
}

/* ---- Atomic Upload State ---- */
static struct {
    int      fd;
    uint32_t mode;
    uint64_t expected;
    uint64_t received;
    uint32_t crc;
    char     target[512];
    char     tmp[544];
} g_up = { .fd = -1 };

static void upload_abort(void)
{
    if (g_up.fd >= 0) {
        close(g_up.fd);
        g_up.fd = -1;
    }
    if (g_up.tmp[0] != '\0') {
        unlink(g_up.tmp);
        g_up.tmp[0] = '\0';
    }
    g_up.target[0] = '\0';
    g_up.expected = 0ULL;
    g_up.received = 0ULL;
}

static void handle_put_begin(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len < 13u) { send_text(fd, seq, EINVAL, "put_begin too short"); return; }
    uint32_t mode = 0u;
    uint64_t total = 0ULL;
    memcpy(&mode, p, 4u);
    memcpy(&total, p + 4u, 8u);
    size_t plen = len - 12u;
    if (plen >= sizeof(g_up.target) || p[12] != '/') {
        send_text(fd, seq, EINVAL, "invalid target path");
        return;
    }
    upload_abort();
    memcpy(g_up.target, p + 12u, plen);
    g_up.target[plen] = '\0';
    g_up.target[strnlen(g_up.target, sizeof(g_up.target) - 1u)] = '\0';
    snprintf(g_up.tmp, sizeof(g_up.tmp), "%s.hot.tmp", g_up.target);
    int ufd = open(g_up.tmp, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (ufd < 0) {
        int e = errno;
        send_text(fd, seq, (uint32_t)e, "open %s failed: %s", g_up.tmp, strerror(e));
        g_up.tmp[0] = '\0';
        return;
    }
    g_up.fd = ufd;
    g_up.mode = mode ? (mode & 07777u) : 0644u;
    g_up.expected = total;
    g_up.received = 0ULL;
    g_up.crc = 0xFFFFFFFFu;
    send_text(fd, seq, 0u, "ready %s (%llu B)", g_up.target, (unsigned long long)total);
}

static void handle_put_chunk(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (g_up.fd < 0) { send_text(fd, seq, EBADF, "no active upload"); return; }
    if (g_up.received + len > g_up.expected) {
        upload_abort();
        send_text(fd, seq, EFBIG, "upload overflow");
        return;
    }
    size_t off = 0u;
    while (off < len) {
        ssize_t w = write(g_up.fd, p + off, len - off);
        if (w < 0) {
            if (errno == EINTR) continue;
            int e = errno;
            upload_abort();
            send_text(fd, seq, (uint32_t)e, "write failed: %s", strerror(e));
            return;
        }
        off += (size_t)w;
    }
    g_up.crc = xr_hotd_crc32_update(g_up.crc, p, len);
    g_up.received += len;
    send_reply(fd, seq, 0u, &g_up.received, sizeof(g_up.received));
}

static void handle_put_finish(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (g_up.fd < 0 || len < 4u) {
        send_text(fd, seq, EINVAL, "no active upload or missing crc");
        return;
    }
    uint32_t want_crc = xr_hotd_get_le32(p);
    uint32_t got_crc = ~g_up.crc;
    if (g_up.received != g_up.expected || got_crc != want_crc) {
        uint64_t r = g_up.received, e = g_up.expected;
        upload_abort();
        send_text(fd, seq, EIO, "verify mismatch: got=%llu/%llu crc=%08x!=%08x",
                  (unsigned long long)r, (unsigned long long)e, got_crc, want_crc);
        return;
    }
    if (fchmod(g_up.fd, (mode_t)g_up.mode) < 0) {
        int e = errno;
        upload_abort();
        send_text(fd, seq, (uint32_t)e, "fchmod failed: %s", strerror(e));
        return;
    }
    (void)fsync(g_up.fd);
    close(g_up.fd);
    g_up.fd = -1;
    if (rename(g_up.tmp, g_up.target) < 0) {
        int e = errno;
        unlink(g_up.tmp);
        g_up.tmp[0] = '\0';
        send_text(fd, seq, (uint32_t)e, "rename failed: %s", strerror(e));
        return;
    }
    char saved[512];
    snprintf(saved, sizeof(saved), "%s", g_up.target);
    uint64_t sz = g_up.received;
    g_up.tmp[0] = '\0';
    g_up.target[0] = '\0';
    send_text(fd, seq, 0u, "installed %s (%llu B crc=%08x)", saved, (unsigned long long)sz, got_crc);
}

static void handle_get_file(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len < 13u) { send_text(fd, seq, EINVAL, "get_file too short"); return; }
    uint64_t off = 0ULL;
    uint32_t max_len = 0u;
    memcpy(&off, p, 8u);
    memcpy(&max_len, p + 8u, 4u);
    if (max_len > XR_HOTD_MAX_PAYLOAD - 8u) max_len = XR_HOTD_MAX_PAYLOAD - 8u;
    char path[512];
    size_t plen = len - 12u;
    if (plen >= sizeof(path)) { send_text(fd, seq, ENAMETOOLONG, "path too long"); return; }
    memcpy(path, p + 12u, plen);
    path[plen] = '\0';
    int rfd = open(path, O_RDONLY);
    if (rfd < 0) {
        int e = errno;
        send_text(fd, seq, (uint32_t)e, "open %s: %s", path, strerror(e));
        return;
    }
    struct stat st;
    if (fstat(rfd, &st) < 0) {
        int e = errno;
        close(rfd);
        send_text(fd, seq, (uint32_t)e, "fstat: %s", strerror(e));
        return;
    }
    uint64_t fsz = (st.st_size > 0) ? (uint64_t)st.st_size : 0ULL;
    memcpy(g_rep_buf, &fsz, 8u);
    size_t got = 0u;
    if (max_len > 0u && off < fsz) {
        uint64_t rem = fsz - off;
        size_t want = (rem < (uint64_t)max_len) ? (size_t)rem : (size_t)max_len;
        while (got < want) {
            ssize_t r = pread(rfd, g_rep_buf + 8u + got, want - got, (off_t)(off + (uint64_t)got));
            if (r > 0) got += (size_t)r;
            else if (r == 0) break;
            else if (errno == EINTR) continue;
            else {
                int e = errno;
                close(rfd);
                send_text(fd, seq, (uint32_t)e, "pread: %s", strerror(e));
                return;
            }
        }
    }
    close(rfd);
    send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)(8u + got));
}

static void handle_stat(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    char path[512];
    if (len == 0u || len >= sizeof(path)) { send_text(fd, seq, EINVAL, "bad path"); return; }
    memcpy(path, p, len);
    path[len] = '\0';
    struct stat st;
    if (lstat(path, &st) < 0) {
        int e = errno;
        send_text(fd, seq, (uint32_t)e, "lstat %s: %s", path, strerror(e));
        return;
    }
    char lnk[512] = "";
    const char *kind = "other";
    if (S_ISREG(st.st_mode)) kind = "file";
    else if (S_ISDIR(st.st_mode)) kind = "dir";
    else if (S_ISLNK(st.st_mode)) {
        kind = "symlink";
        ssize_t n = readlink(path, lnk, sizeof(lnk) - 1u);
        if (n > 0) lnk[n] = '\0';
    }
    send_text(fd, seq, 0u, "type=%s mode=%04o size=%llu link=%s",
              kind, (unsigned)(st.st_mode & 07777u), (unsigned long long)st.st_size, lnk);
}

static void handle_revert(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    char path[512];
    if (len == 0u || len >= sizeof(path)) { send_text(fd, seq, EINVAL, "bad path"); return; }
    memcpy(path, p, len);
    path[len] = '\0';
    char bak[560];
    snprintf(bak, sizeof(bak), "%s.orig", path);
    struct stat st;
    if (lstat(bak, &st) < 0) {
        send_text(fd, seq, ENOENT, "no backup %s", bak);
        return;
    }
    if (rename(bak, path) < 0) {
        int e = errno;
        send_text(fd, seq, (uint32_t)e, "revert rename failed: %s", strerror(e));
        return;
    }
    send_text(fd, seq, 0u, "reverted %s from %s", path, bak);
}

static size_t spawn_capture(char *const argv[], uint8_t *out, size_t cap, uint32_t timeout_ms, int32_t *exit_out)
{
    int pfd[2];
    if (pipe(pfd) < 0) {
        if (exit_out) *exit_out = -errno;
        return 0u;
    }
    posix_spawn_file_actions_t fa;
    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addclose(&fa, pfd[0]);
    posix_spawn_file_actions_adddup2(&fa, pfd[1], STDOUT_FILENO);
    posix_spawn_file_actions_adddup2(&fa, pfd[1], STDERR_FILENO);
    posix_spawn_file_actions_addclose(&fa, pfd[1]);
    pid_t pid = 0;
    int rc = posix_spawn(&pid, argv[0], &fa, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    close(pfd[1]);
    if (rc != 0) {
        close(pfd[0]);
        if (exit_out) *exit_out = -rc;
        return 0u;
    }
#ifndef HOTD_HOST_TEST
    (void)setpriority(PRIO_DARWIN_PROCESS, (id_t)pid, 0);
#endif
    size_t used = 0u;
    uint64_t t0 = monotonic_ms();
    for (;;) {
        if (g_stop || (monotonic_ms() - t0) >= timeout_ms) {
            kill(pid, SIGKILL);
            break;
        }
        struct pollfd pf = { .fd = pfd[0], .events = POLLIN };
        int pr = poll(&pf, 1, 100);
        if (pr < 0 && errno == EINTR) continue;
        if (pr > 0) {
            size_t chunk = (cap - used > 16384u) ? 16384u : (cap - used);
            if (chunk == 0u) break;
            ssize_t r = read(pfd[0], out + used, chunk);
            if (r > 0) used += (size_t)r;
            else if (r == 0) break;
            else if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) break;
        }
    }
    close(pfd[0]);
    int wstat = 0;
    (void)waitpid(pid, &wstat, 0);
    if (exit_out) {
        *exit_out = WIFEXITED(wstat) ? (int32_t)WEXITSTATUS(wstat) : -WTERMSIG(wstat);
    }
    return used;
}

static void handle_run(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len == 0u || len >= 4096u) { send_text(fd, seq, EINVAL, "bad argv"); return; }
    char argbuf[4096];
    memcpy(argbuf, p, len);
    argbuf[len] = '\0';
    char *argv[64];
    int argc = 0;
    size_t pos = 0u;
    while (pos < len && argc < 63) {
        if (argbuf[pos] == '\0') { pos++; continue; }
        argv[argc++] = argbuf + pos;
        pos += strlen(argbuf + pos) + 1u;
    }
    argv[argc] = NULL;
    if (argc == 0) { send_text(fd, seq, EINVAL, "empty argv"); return; }
    int32_t rc = 0;
    size_t got = spawn_capture(argv, g_rep_buf + 4u, 256u * 1024u - 4u, 20000u, &rc);
    memcpy(g_rep_buf, &rc, 4u);
    send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)(4u + got));
}

#ifndef HOTD_HOST_TEST
static struct kinfo_proc *fetch_procs(size_t *out_count)
{
    int mib[4] = { CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0 };
    size_t sz = 0u;
    if (sysctl(mib, 4, NULL, &sz, NULL, 0) < 0 || sz == 0u) return NULL;
    sz += sz / 4u + 4096u;
    struct kinfo_proc *kp = (struct kinfo_proc *)malloc(sz);
    if (!kp) return NULL;
    if (sysctl(mib, 4, kp, &sz, NULL, 0) < 0) { free(kp); return NULL; }
    *out_count = sz / sizeof(struct kinfo_proc);
    return kp;
}

static void handle_ps(int fd, uint32_t seq)
{
    size_t count = 0u;
    struct kinfo_proc *kp = fetch_procs(&count);
    if (!kp) { send_text(fd, seq, errno ? (uint32_t)errno : EIO, "sysctl KERN_PROC_ALL failed"); return; }
    size_t used = 0u;
    for (size_t i = 0u; i < count && used + 128u < XR_HOTD_MAX_PAYLOAD; i++) {
        int n = snprintf((char *)g_rep_buf + used, XR_HOTD_MAX_PAYLOAD - used, "%d\t%d\t%.16s\n",
                         (int)kp[i].kp_proc.p_pid, (int)kp[i].kp_eproc.e_ppid, kp[i].kp_proc.p_comm);
        if (n > 0) used += (size_t)n;
    }
    free(kp);
    send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)used);
}

static void handle_respring(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    const char *def = "backboardd SpringBoard WidgetRenderer_Default iconservicesagent";
    char names[1024];
    if (len == 0u) {
        snprintf(names, sizeof(names), "%s", def);
    } else {
        size_t n = (len < sizeof(names) - 1u) ? len : (sizeof(names) - 1u);
        memcpy(names, p, n);
        names[n] = '\0';
    }
    char *targets[32];
    int nt = 0;
    for (char *tok = strtok(names, " \t\r\n,"); tok && nt < 32; tok = strtok(NULL, " \t\r\n,")) {
        targets[nt++] = tok;
    }
    size_t count = 0u;
    struct kinfo_proc *kp = fetch_procs(&count);
    if (!kp) { send_text(fd, seq, EIO, "sysctl KERN_PROC_ALL failed"); return; }
    pid_t self = getpid();
    char out[2048];
    size_t used = 0u;
    for (size_t i = 0u; i < count; i++) {
        pid_t pid = kp[i].kp_proc.p_pid;
        if (pid <= 1 || pid == self) continue;
        for (int t = 0; t < nt; t++) {
            if (strncmp(kp[i].kp_proc.p_comm, targets[t], MAXCOMLEN) == 0) {
                int rc = kill(pid, SIGKILL);
                int n = snprintf(out + used, sizeof(out) - used, "%s[%d]=%s ",
                                 kp[i].kp_proc.p_comm, (int)pid, rc == 0 ? "killed" : strerror(errno));
                if (n > 0 && used + (size_t)n < sizeof(out)) used += (size_t)n;
                break;
            }
        }
    }
    free(kp);
    if (used == 0u) snprintf(out, sizeof(out), "no matching processes");
    send_reply(fd, seq, 0u, out, (uint32_t)strlen(out));
}

static void handle_sysctl(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    char buf[1536];
    if (len == 0u || len >= sizeof(buf)) { send_text(fd, seq, EINVAL, "bad sysctl arg"); return; }
    memcpy(buf, p, len);
    buf[len] = '\0';
    char *eq = strchr(buf, '=');
    if (eq != NULL) {
        *eq = '\0';
        const char *val = eq + 1;
        if (sysctlbyname(buf, NULL, NULL, (void *)val, strlen(val)) < 0) {
            int e = errno;
            send_text(fd, seq, (uint32_t)e, "sysctl set %s: %s", buf, strerror(e));
            return;
        }
    }
    char out[2048];
    size_t olen = sizeof(out) - 1u;
    if (sysctlbyname(buf, out, &olen, NULL, 0) < 0) {
        int e = errno;
        send_text(fd, seq, (uint32_t)e, "sysctl get %s: %s", buf, strerror(e));
        return;
    }
    out[olen] = '\0';
    send_reply(fd, seq, 0u, out, (uint32_t)olen);
}

static void handle_os_log(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    uint32_t max_bytes = 65536u;
    uint32_t last_sec = 30u;
    char pred[512] = "";
    if (len >= 4u) max_bytes = xr_hotd_get_le32(p);
    if (len >= 8u) last_sec = xr_hotd_get_le32(p + 4u);
    if (len > 8u) {
        size_t plen = len - 8u;
        if (plen >= sizeof(pred)) plen = sizeof(pred) - 1u;
        memcpy(pred, p + 8u, plen);
        pred[plen] = '\0';
    }
    if (max_bytes == 0u || max_bytes > 262144u) max_bytes = 65536u;
    if (last_sec == 0u || last_sec > 3600u) last_sec = 30u;

    /* Prefer /usr/bin/log show --style compact --last <N>s when available */
    if (access("/usr/bin/log", X_OK) == 0) {
        char last_arg[32];
        snprintf(last_arg, sizeof(last_arg), "%us", last_sec);
        char *argv[10];
        int ac = 0;
        argv[ac++] = (char *)"/usr/bin/log";
        argv[ac++] = (char *)"show";
        argv[ac++] = (char *)"--style";
        argv[ac++] = (char *)"compact";
        argv[ac++] = (char *)"--last";
        argv[ac++] = last_arg;
        if (pred[0] != '\0') {
            argv[ac++] = (char *)"--predicate";
            argv[ac++] = pred;
        }
        argv[ac] = NULL;
        int32_t rc = 0;
        size_t got = spawn_capture(argv, g_rep_buf, max_bytes, 10000u, &rc);
        if (got > 0u) {
            send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)got);
            return;
        }
    }
    /* Fallback: kernel message buffer sysctl kern.msgbuf */
    size_t sz = max_bytes;
    if (sysctlbyname("kern.msgbuf", g_rep_buf, &sz, NULL, 0) == 0 && sz > 0u) {
        send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)sz);
        return;
    }
    send_text(fd, seq, 0u, "[os_log] no /usr/bin/log or kern.msgbuf entries (last=%us)", last_sec);
}
#else
static void handle_ps(int fd, uint32_t seq)
{
    send_text(fd, seq, 0u, "%d\t%d\tviolin-hotd\n", (int)getpid(), (int)getppid());
}

static void handle_respring(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    (void)p; (void)len;
    send_text(fd, seq, 0u, "host-test respring noop");
}

static void handle_sysctl(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    char key[256];
    size_t n = (len < sizeof(key) - 1u) ? len : (sizeof(key) - 1u);
    memcpy(key, p, n);
    key[n] = '\0';
    send_text(fd, seq, 0u, "host-sysctl(%s)=ok", key);
}

static void handle_os_log(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    uint32_t last_sec = (len >= 8u) ? xr_hotd_get_le32(p + 4u) : 30u;
    const char *flt = (len > 8u && p[8] != '\0') ? (const char *)(p + 8u) : "*";
    send_text(fd, seq, 0u, "[violin-os_log] host-test last=%us filter=%s ok\n", last_sec, flt);
}
#endif

/* ---- 16-Way Multiplexed Non-Blocking TCP Port-Forwarding Tunnel ---- */
struct hot_tunnel {
    int      fd;
    bool     used;
    bool     shut_wr;
    bool     want_shut_wr;
    uint32_t tx_off;
    uint32_t tx_len;
    uint8_t  tx_buf[XR_HOTD_TUN_TX_CAP];
};

static struct hot_tunnel g_tunnels[XR_HOTD_MAX_TUNNELS];

static void tun_slot_close(uint32_t id)
{
    if (id >= XR_HOTD_MAX_TUNNELS || !g_tunnels[id].used) return;
    if (g_tunnels[id].fd >= 0) close(g_tunnels[id].fd);
    g_tunnels[id].fd = -1;
    g_tunnels[id].used = false;
    g_tunnels[id].shut_wr = false;
    g_tunnels[id].want_shut_wr = false;
    g_tunnels[id].tx_off = 0u;
    g_tunnels[id].tx_len = 0u;
}

static uint32_t tun_close_all(void)
{
    uint32_t closed = 0u;
    for (uint32_t i = 0u; i < XR_HOTD_MAX_TUNNELS; i++) {
        if (g_tunnels[i].used) { tun_slot_close(i); closed++; }
    }
    return closed;
}

static int tun_set_nonblock(int sfd)
{
    int fl = fcntl(sfd, F_GETFL, 0);
    if (fl < 0 || fcntl(sfd, F_SETFL, fl | O_NONBLOCK) < 0) return -1;
    int one = 1;
    (void)setsockopt(sfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
#ifdef SO_NOSIGPIPE
    (void)setsockopt(sfd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
    return 0;
}

static bool tun_flush_tx(uint32_t id)
{
    struct hot_tunnel *t = &g_tunnels[id];
    while (t->tx_len > 0u) {
        ssize_t w = send(t->fd, t->tx_buf + t->tx_off, t->tx_len, MSG_DONTWAIT);
        if (w > 0) {
            t->tx_off += (uint32_t)w;
            t->tx_len -= (uint32_t)w;
            if (t->tx_len == 0u) t->tx_off = 0u;
        } else if (w < 0 && errno == EINTR) {
            continue;
        } else if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            break;
        } else {
            return false;
        }
    }
    if (t->tx_len == 0u && t->want_shut_wr && !t->shut_wr) {
        (void)shutdown(t->fd, SHUT_WR);
        t->shut_wr = true;
    }
    return true;
}

static bool tun_queue_tx(uint32_t id, const uint8_t *data, uint32_t len, bool eof)
{
    struct hot_tunnel *t = &g_tunnels[id];
    if (!t->used || t->shut_wr) return false;
    uint32_t off = 0u;
    if (t->tx_len == 0u && len > 0u) {
        while (off < len) {
            ssize_t w = send(t->fd, data + off, len - off, MSG_DONTWAIT);
            if (w > 0) off += (uint32_t)w;
            else if (w < 0 && errno == EINTR) continue;
            else if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) break;
            else return false;
        }
    }
    uint32_t rem = len - off;
    if (rem > 0u) {
        if (t->tx_off > 0u) {
            if (t->tx_len > 0u) memmove(t->tx_buf, t->tx_buf + t->tx_off, t->tx_len);
            t->tx_off = 0u;
        }
        if (rem > XR_HOTD_TUN_TX_CAP - t->tx_len) return false;
        memcpy(t->tx_buf + t->tx_len, data + off, rem);
        t->tx_len += rem;
    }
    if (eof) {
        t->want_shut_wr = true;
        if (t->tx_len == 0u && !t->shut_wr) {
            (void)shutdown(t->fd, SHUT_WR);
            t->shut_wr = true;
        }
    }
    return true;
}

static void handle_tun_open(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len < 4u) { send_text(fd, seq, EINVAL, "tun_open too short"); return; }
    uint16_t port = (uint16_t)(p[0] | ((uint16_t)p[1] << 8u));
    if (port == 0u) { send_text(fd, seq, EINVAL, "tun_open port=0"); return; }
    char host[64] = "127.0.0.1";
    if (len > 4u) {
        size_t hl = len - 4u;
        if (hl >= sizeof(host)) hl = sizeof(host) - 1u;
        memcpy(host, p + 4u, hl);
        host[hl] = '\0';
        host[strnlen(host, sizeof(host) - 1u)] = '\0';
        if (host[0] == '\0' || strcmp(host, "localhost") == 0) strcpy(host, "127.0.0.1");
    }
    struct sockaddr_in sin;
    memset(&sin, 0, sizeof(sin));
    sin.sin_family = AF_INET;
    sin.sin_port = htons(port);
    if (inet_pton(AF_INET, host, &sin.sin_addr) != 1) {
        send_text(fd, seq, EINVAL, "bad ipv4: %s", host);
        return;
    }
    uint32_t slot = XR_HOTD_MAX_TUNNELS;
    for (uint32_t i = 0u; i < XR_HOTD_MAX_TUNNELS; i++) {
        if (!g_tunnels[i].used) { slot = i; break; }
    }
    if (slot >= XR_HOTD_MAX_TUNNELS) {
        send_text(fd, seq, EMFILE, "max %u tunnels reached", XR_HOTD_MAX_TUNNELS);
        return;
    }
    int sfd = socket(AF_INET, SOCK_STREAM, 0);
    if (sfd < 0 || tun_set_nonblock(sfd) < 0) {
        int e = errno;
        if (sfd >= 0) close(sfd);
        send_text(fd, seq, (uint32_t)e, "socket/fcntl: %s", strerror(e));
        return;
    }
    int rc = connect(sfd, (struct sockaddr *)&sin, sizeof(sin));
    if (rc < 0 && errno != EINPROGRESS) {
        int e = errno;
        close(sfd);
        send_text(fd, seq, (uint32_t)e, "connect %s:%u: %s", host, (unsigned)port, strerror(e));
        return;
    }
    if (rc < 0) {
        bool ok = false;
        for (int waited = 0; waited < 3000 && !g_stop; waited += 50) {
            struct pollfd pf = { .fd = sfd, .events = POLLOUT };
            int pr = poll(&pf, 1, 50);
            if (pr > 0) {
                int soerr = 0;
                socklen_t sl = sizeof(soerr);
                if (getsockopt(sfd, SOL_SOCKET, SO_ERROR, &soerr, &sl) < 0) soerr = errno;
                if (soerr != 0) {
                    close(sfd);
                    send_text(fd, seq, (uint32_t)soerr, "connect %s:%u: %s", host, (unsigned)port, strerror(soerr));
                    return;
                }
                ok = true;
                break;
            }
        }
        if (!ok) {
            close(sfd);
            send_text(fd, seq, ETIMEDOUT, "connect %s:%u timed out", host, (unsigned)port);
            return;
        }
    }
    g_tunnels[slot].fd = sfd;
    g_tunnels[slot].used = true;
    g_tunnels[slot].shut_wr = false;
    g_tunnels[slot].want_shut_wr = false;
    g_tunnels[slot].tx_off = 0u;
    g_tunnels[slot].tx_len = 0u;
    uint8_t rep[8];
    xr_hotd_put_le32(rep, slot);
    xr_hotd_put_le32(rep + 4u, XR_HOTD_TUN_TX_CAP);
    send_reply(fd, seq, 0u, rep, sizeof(rep));
}

static void handle_tun_close(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len < 4u) { send_text(fd, seq, EINVAL, "tun_close too short"); return; }
    uint32_t id = xr_hotd_get_le32(p);
    uint32_t flags = (len >= 8u) ? xr_hotd_get_le32(p + 4u) : 0u;
    if (id >= XR_HOTD_MAX_TUNNELS) { send_text(fd, seq, EINVAL, "bad tun_id"); return; }
    if (g_tunnels[id].used) {
        if ((flags & HOTD_TUN_CLOSE_SHUT_WR) != 0u) {
            g_tunnels[id].want_shut_wr = true;
            if (!tun_flush_tx(id)) tun_slot_close(id);
        } else {
            tun_slot_close(id);
        }
    }
    uint8_t rep[4];
    xr_hotd_put_le32(rep, id);
    send_reply(fd, seq, 0u, rep, sizeof(rep));
}

static void handle_tun_xfer(int fd, uint32_t seq, const uint8_t *p, uint32_t len)
{
    if (len < 12u) { send_text(fd, seq, EINVAL, "tun_xfer too short"); return; }
    uint32_t wait_ms = xr_hotd_get_le32(p);
    uint32_t max_rx  = xr_hotd_get_le32(p + 4u);
    uint32_t tx_cnt  = xr_hotd_get_le32(p + 8u);
    if (wait_ms > HOTD_TUN_WAIT_MAX_MS) wait_ms = HOTD_TUN_WAIT_MAX_MS;
    uint32_t cap_rx = XR_HOTD_MAX_PAYLOAD - XR_HOTD_TUN_XFER_HDR_SIZE - 256u;
    if (max_rx > cap_rx) max_rx = cap_rx;

    uint32_t eof_mask = 0u;
    size_t pos = 12u;
    for (uint32_t i = 0u; i < tx_cnt; i++) {
        if (pos + 12u > len) { send_text(fd, seq, EINVAL, "truncated tx hdr"); return; }
        uint32_t tid = xr_hotd_get_le32(p + pos);
        uint32_t tfl = xr_hotd_get_le32(p + pos + 4u);
        uint32_t dln = xr_hotd_get_le32(p + pos + 8u);
        pos += 12u;
        if (dln > len - pos) { send_text(fd, seq, EINVAL, "truncated tx data"); return; }
        if (tid < XR_HOTD_MAX_TUNNELS && g_tunnels[tid].used) {
            if (!tun_queue_tx(tid, p + pos, dln, (tfl & HOTD_TUN_TX_FLAG_EOF) != 0u)) {
                eof_mask |= (1u << tid);
                tun_slot_close(tid);
            }
        } else if (tid < XR_HOTD_MAX_TUNNELS) {
            eof_mask |= (1u << tid);
        }
        pos += dln;
    }

    struct pollfd pfds[XR_HOTD_MAX_TUNNELS];
    uint32_t pids[XR_HOTD_MAX_TUNNELS];
    nfds_t nfds = 0;
    for (uint32_t i = 0u; i < XR_HOTD_MAX_TUNNELS; i++) {
        if (!g_tunnels[i].used) continue;
        if (g_tunnels[i].tx_len > 0u && !tun_flush_tx(i)) {
            eof_mask |= (1u << i);
            tun_slot_close(i);
            continue;
        }
        pfds[nfds].fd = g_tunnels[i].fd;
        pfds[nfds].events = POLLIN | (g_tunnels[i].tx_len > 0u ? POLLOUT : 0);
        pfds[nfds].revents = 0;
        pids[nfds++] = i;
    }
    int pr = 0;
    if (nfds > 0) {
        pr = poll(pfds, nfds, 0);
        if (pr == 0 && wait_ms > 0u && !g_stop && eof_mask == 0u) {
            pr = poll(pfds, nfds, (int)wait_ms);
        }
    } else if (wait_ms > 0u && !g_stop && eof_mask == 0u) {
        (void)poll(NULL, 0, (int)wait_ms);
    }

    size_t out_pos = XR_HOTD_TUN_XFER_HDR_SIZE;
    uint32_t rx_cnt = 0u;
    uint32_t rx_budget = max_rx;
    if (pr > 0) {
        for (nfds_t k = 0; k < nfds; k++) {
            uint32_t id = pids[k];
            if (!g_tunnels[id].used) continue;
            short rev = pfds[k].revents;
            if ((rev & POLLOUT) && g_tunnels[id].tx_len > 0u && !tun_flush_tx(id)) {
                eof_mask |= (1u << id);
                tun_slot_close(id);
                continue;
            }
            if ((rev & (POLLIN | POLLHUP | POLLERR)) && rx_budget > 8u && out_pos + 8u < XR_HOTD_MAX_PAYLOAD) {
                uint32_t room = (uint32_t)(XR_HOTD_MAX_PAYLOAD - out_pos - 8u);
                uint32_t want = (rx_budget < room) ? rx_budget : room;
                ssize_t r = recv(g_tunnels[id].fd, g_rep_buf + out_pos + 8u, want, MSG_DONTWAIT);
                if (r > 0) {
                    xr_hotd_put_le32(g_rep_buf + out_pos, id);
                    xr_hotd_put_le32(g_rep_buf + out_pos + 4u, (uint32_t)r);
                    out_pos += 8u + (size_t)r;
                    rx_budget -= (uint32_t)r;
                    rx_cnt++;
                } else if (r == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
                    eof_mask |= (1u << id);
                    tun_slot_close(id);
                }
            } else if ((rev & (POLLERR | POLLNVAL)) != 0) {
                eof_mask |= (1u << id);
                tun_slot_close(id);
            }
        }
    }

    XringHotdTunXferRepHdr rh;
    memset(&rh, 0, sizeof(rh));
    rh.eof_mask = eof_mask;
    rh.rx_count = rx_cnt;
    for (uint32_t i = 0u; i < XR_HOTD_MAX_TUNNELS; i++) {
        if (g_tunnels[i].used) {
            rh.active_mask |= (1u << i);
            rh.tx_free[i] = g_tunnels[i].shut_wr ? 0u : (XR_HOTD_TUN_TX_CAP - g_tunnels[i].tx_len);
        }
    }
    (void)xr_hotd_tun_hdr_encode(g_rep_buf, &rh);
    send_reply(fd, seq, 0u, g_rep_buf, (uint32_t)out_pos);
}

static void dispatch_request(int fd, uint32_t op, uint32_t seq, const uint8_t *payload, uint32_t len)
{
    switch (op) {
    case XR_HOTD_OP_PING:
        send_text(fd, seq, 0u, "violin-hotd v1.0 pid=%d up=%lds dev=%s",
                  (int)getpid(), (long)(time(NULL) - g_start_time), g_dev_path);
        break;
    case XR_HOTD_OP_PUT_BEGIN:  handle_put_begin(fd, seq, payload, len); break;
    case XR_HOTD_OP_PUT_CHUNK:  handle_put_chunk(fd, seq, payload, len); break;
    case XR_HOTD_OP_PUT_FINISH: handle_put_finish(fd, seq, payload, len); break;
    case XR_HOTD_OP_GET_FILE:   handle_get_file(fd, seq, payload, len); break;
    case XR_HOTD_OP_SYSCTL:     handle_sysctl(fd, seq, payload, len); break;
    case XR_HOTD_OP_RESPRING:   handle_respring(fd, seq, payload, len); break;
    case XR_HOTD_OP_REVERT:     handle_revert(fd, seq, payload, len); break;
    case XR_HOTD_OP_PS:         handle_ps(fd, seq); break;
    case XR_HOTD_OP_RUN:        handle_run(fd, seq, payload, len); break;
    case XR_HOTD_OP_BENCH_RX:   send_reply(fd, seq, 0u, &len, sizeof(len)); break;
    case XR_HOTD_OP_BENCH_TX: {
        uint32_t want = (len >= 4u) ? xr_hotd_get_le32(payload) : 65536u;
        if (want > XR_HOTD_MAX_PAYLOAD) want = XR_HOTD_MAX_PAYLOAD;
        for (uint32_t i = 0u; i < want; i++) g_rep_buf[i] = (uint8_t)(i & 0xFFu);
        send_reply(fd, seq, 0u, g_rep_buf, want);
        break;
    }
    case XR_HOTD_OP_STAT:       handle_stat(fd, seq, payload, len); break;
    case XR_HOTD_OP_TUN_OPEN:   handle_tun_open(fd, seq, payload, len); break;
    case XR_HOTD_OP_TUN_CLOSE:  handle_tun_close(fd, seq, payload, len); break;
    case XR_HOTD_OP_TUN_XFER:   handle_tun_xfer(fd, seq, payload, len); break;
    case XR_HOTD_OP_TUN_RESET:  send_text(fd, seq, 0u, "reset closed=%u", tun_close_all()); break;
    case XR_HOTD_OP_OS_LOG:     handle_os_log(fd, seq, payload, len); break;
    default:                    send_text(fd, seq, ENOSYS, "unknown op %u", op); break;
    }
}

static void serve_fd(int fd)
{
    uint8_t rx_chunk[HOTD_RX_BUF_CAP];
    XringHotdFrameDecoder dec;
    xr_hotd_decoder_init(&dec, true, g_req_buf, XR_HOTD_MAX_PAYLOAD);

    while (!g_stop) {
        ssize_t r = read(fd, rx_chunk, sizeof(rx_chunk));
        if (r > 0) {
            size_t off = 0u;
            while (off < (size_t)r && !g_stop) {
                /* Feed byte-by-byte only until magic/header sync; fast-feed remaining payload */
                int rc = xr_hotd_decoder_feed(&dec, &rx_chunk[off], 1u);
                off++;
                if (rc == XR_HOTD_DEC_OK) {
                    dispatch_request(fd, dec.op_or_status, dec.seq, g_req_buf, dec.payload_len);
                } else if (rc == XR_HOTD_DEC_CRC_ERR) {
                    send_text(fd, dec.seq, EBADMSG, "request crc mismatch");
                } else if (rc == XR_HOTD_DEC_TOO_LARGE) {
                    send_text(fd, dec.seq, EMSGSIZE, "request payload too large");
                }
            }
        } else if (r == 0) {
#ifdef HOTD_HOST_TEST
            break;
#else
            sleep_us(5000u);
#endif
        } else if (errno == EINTR) {
            continue;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            sleep_us(2000u);
        } else {
            break;
        }
    }
    upload_abort();
    (void)tun_close_all();
}

int main(int argc, char **argv)
{
    g_start_time = time(NULL);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
#ifndef HOTD_HOST_TEST
    configure_interactive_qos();
#endif

    int direct_fd = -1;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--dev") == 0 && i + 1 < argc) {
            g_dev_path = argv[++i];
        } else if (strcmp(argv[i], "--stdio") == 0) {
            direct_fd = STDIN_FILENO;
        }
    }
    const char *env_dev = getenv("VIOLIN_HOTD_DEV");
    if (env_dev && env_dev[0] != '\0') g_dev_path = env_dev;

    if (direct_fd >= 0) {
        /* Host loopback / socketpair test mode */
        serve_fd(direct_fd);
        return 0;
    }

    while (!g_stop) {
        int fd = open(g_dev_path, O_RDWR);
        if (fd < 0) {
#ifdef HOTD_HOST_TEST
            return 1;
#else
            sleep_us(200000u);
            continue;
#endif
        }
        serve_fd(fd);
        close(fd);
#ifdef HOTD_HOST_TEST
        break;
#endif
    }
    return 0;
}
