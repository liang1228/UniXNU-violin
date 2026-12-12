/* SPDX-License-Identifier: BSD-2-Clause-Patent
 * violin-sample-proc: Lightweight arm64e-apple-ios27 Mach CPU & stack sampler.
 * Invoked via `hot.py run /usr/libexec/violin-sample-proc <pid> <duration_ms>`.
 */
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <mach-o/dyld_images.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
extern kern_return_t mach_vm_read_overwrite(
    vm_map_read_t target_task,
    uint64_t address,
    uint64_t size,
    uint64_t data,
    uint64_t *outsize);

static inline uint64_t strip_pac(uint64_t p)
{
    return p & 0x7FFFFFFFFFULL;
}

static inline uint64_t now_us_mono(void)
{
    static mach_timebase_info_data_t tb;
    if (tb.denom == 0u) mach_timebase_info(&tb);
    return (mach_absolute_time() * tb.numer) / (tb.denom * 1000ULL);
}

#define MAX_PC_BUCKETS 4096u
struct pc_bucket {
    uint64_t addr;
    uint32_t count;
};

static void add_pc(struct pc_bucket *tab, uint64_t addr)
{
    if (addr == 0ULL) return;
    uint32_t h = (uint32_t)((addr >> 2u) * 2654435761ULL) & (MAX_PC_BUCKETS - 1u);
    for (uint32_t p = 0u; p < MAX_PC_BUCKETS; p++) {
        uint32_t idx = (h + p) & (MAX_PC_BUCKETS - 1u);
        if (tab[idx].addr == addr) { tab[idx].count++; return; }
        if (tab[idx].addr == 0ULL) { tab[idx].addr = addr; tab[idx].count = 1u; return; }
    }
}

static int cmp_pc(const void *a, const void *b)
{
    const struct pc_bucket *ba = (const struct pc_bucket *)a;
    const struct pc_bucket *bb = (const struct pc_bucket *)b;
    return (bb->count > ba->count) - (bb->count < ba->count);
}

struct th_stat {
    uint64_t tid;
    uint64_t first_us;
    uint64_t last_us;
    uint32_t samples;
    char name[64];
};

static int cmp_th(const void *a, const void *b)
{
    const struct th_stat *ta = (const struct th_stat *)a;
    const struct th_stat *tb = (const struct th_stat *)b;
    uint64_t da = ta->last_us - ta->first_us;
    uint64_t db = tb->last_us - tb->first_us;
    return (db > da) - (db < da);
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        printf("usage: violin-sample-proc <pid> <duration_ms> [spawn_cmd...]\n");
        return 2;
    }
    int pid = atoi(argv[1]);
    int dur_ms = atoi(argv[2]);
    if (dur_ms <= 0 || dur_ms > 60000) dur_ms = 2000;

    mach_port_t task = MACH_PORT_NULL;
    kern_return_t kr = task_for_pid(mach_task_self(), pid, &task);
    if (kr != KERN_SUCCESS) {
        printf("task_for_pid(%d) failed: 0x%x\n", pid, kr);
        return 1;
    }

    struct task_dyld_info dyld_info;
    mach_msg_type_number_t cnt = TASK_DYLD_INFO_COUNT;
    if (task_info(task, TASK_DYLD_INFO, (task_info_t)&dyld_info, &cnt) == KERN_SUCCESS) {
        struct dyld_all_image_infos aii;
        uint64_t outsz = 0ULL;
        if (mach_vm_read_overwrite(task, dyld_info.all_image_info_addr, sizeof(aii),
                                   (uint64_t)(uintptr_t)&aii, &outsz) == KERN_SUCCESS) {
            printf("SLIDE 0x%llx images=%u\n", (unsigned long long)aii.sharedCacheSlide, aii.infoArrayCount);
            uint32_t n = (aii.infoArrayCount > 512u) ? 512u : aii.infoArrayCount;
            struct dyld_image_info *arr = (struct dyld_image_info *)calloc(n, sizeof(*arr));
            if (arr != NULL &&
                mach_vm_read_overwrite(task, (uint64_t)(uintptr_t)aii.infoArray, n * sizeof(*arr),
                                       (uint64_t)(uintptr_t)arr, &outsz) == KERN_SUCCESS) {
                for (uint32_t i = 0u; i < n; i++) {
                    char path[256] = {0};
                    (void)mach_vm_read_overwrite(task, (uint64_t)(uintptr_t)arr[i].imageFilePath,
                                                 sizeof(path) - 1u, (uint64_t)(uintptr_t)path, &outsz);
                    uint64_t base = (uint64_t)(uintptr_t)arr[i].imageLoadAddress;
                    if (base < 0x180000000ULL || strstr(path, "Violin") || strstr(path, "Mali") || strstr(path, "Metal")) {
                        printf("IMG 0x%llx %s\n", (unsigned long long)base, path);
                    }
                }
            }
            free(arr);
        }
    }

    pid_t child = 0;
    if (argc > 3) {
        (void)posix_spawn(&child, argv[3], NULL, NULL, &argv[3], environ);
    }

    static struct pc_bucket self_pc[MAX_PC_BUCKETS];
    static struct pc_bucket incl_pc[MAX_PC_BUCKETS];
    struct th_stat tstats[128];
    memset(tstats, 0, sizeof(tstats));
    int n_tstats = 0;
    uint32_t active_samples = 0u;
    uint64_t t_start = now_us_mono();
    uint64_t t_end = t_start + (uint64_t)dur_ms * 1000ULL;
    int iter = 0;

    while (now_us_mono() < t_end) {
        thread_act_array_t threads = NULL;
        mach_msg_type_number_t tcnt = 0;
        if (task_threads(task, &threads, &tcnt) == KERN_SUCCESS) {
            for (mach_msg_type_number_t ti = 0; ti < tcnt; ti++) {
                thread_identifier_info_data_t idinfo;
                memset(&idinfo, 0, sizeof(idinfo));
                mach_msg_type_number_t idcnt = THREAD_IDENTIFIER_INFO_COUNT;
                (void)thread_info(threads[ti], THREAD_IDENTIFIER_INFO, (thread_info_t)&idinfo, &idcnt);

                thread_basic_info_data_t bi;
                mach_msg_type_number_t bicnt = THREAD_BASIC_INFO_COUNT;
                if (thread_info(threads[ti], THREAD_BASIC_INFO, (thread_info_t)&bi, &bicnt) == KERN_SUCCESS) {
                    uint64_t cpu_us = (uint64_t)bi.user_time.seconds * 1000000ULL + (uint64_t)bi.user_time.microseconds +
                                      (uint64_t)bi.system_time.seconds * 1000000ULL + (uint64_t)bi.system_time.microseconds;
                    int found = -1;
                    for (int p = 0; p < n_tstats; p++) {
                        if (tstats[p].tid == idinfo.thread_id) { found = p; break; }
                    }
                    if (found < 0 && n_tstats < 128) {
                        thread_extended_info_data_t ext;
                        memset(&ext, 0, sizeof(ext));
                        mach_msg_type_number_t extcnt = THREAD_EXTENDED_INFO_COUNT;
                        (void)thread_info(threads[ti], THREAD_EXTENDED_INFO, (thread_info_t)&ext, &extcnt);
                        found = n_tstats++;
                        tstats[found].tid = idinfo.thread_id;
                        tstats[found].first_us = cpu_us;
                        tstats[found].last_us = cpu_us;
                        strncpy(tstats[found].name, ext.pth_name, 63u);
                    } else if (found >= 0) {
                        tstats[found].last_us = cpu_us;
                    }
                    if (iter > 0 && bi.run_state == TH_STATE_RUNNING && found >= 0) {
                        uint64_t regs[36] = {0};
                        mach_msg_type_number_t scnt = 68; /* ARM_THREAD_STATE64_COUNT */
                        if (thread_get_state(threads[ti], 6, (thread_state_t)regs, &scnt) == KERN_SUCCESS) {
                            uint64_t fp = strip_pac(regs[29]);
                            uint64_t lr = strip_pac(regs[30]);
                            uint64_t pc = strip_pac(regs[32]);
                            tstats[found].samples++;
                            active_samples++;
                            add_pc(self_pc, pc);
                            add_pc(incl_pc, pc);
                            if (lr && lr != pc) add_pc(incl_pc, lr);
                            uint64_t cur_fp = fp;
                            for (int f = 0; f < 16 && cur_fp > 0x100000000ULL && (cur_fp & 7ULL) == 0ULL; f++) {
                                uint64_t pair[2] = {0, 0};
                                uint64_t outsz = 0ULL;
                                if (mach_vm_read_overwrite(task, cur_fp, 16u, (uint64_t)(uintptr_t)pair, &outsz) != KERN_SUCCESS) break;
                                uint64_t next_fp = strip_pac(pair[0]);
                                uint64_t ret = strip_pac(pair[1]);
                                if (ret) add_pc(incl_pc, ret);
                                if (next_fp <= cur_fp || (next_fp - cur_fp) > 0x1000000ULL) break;
                                cur_fp = next_fp;
                            }
                        }
                    }
                }
                mach_port_deallocate(mach_task_self(), threads[ti]);
            }
            vm_deallocate(mach_task_self(), (vm_address_t)threads, tcnt * sizeof(thread_t));
        }
        iter++;
        usleep(1500);
    }

    if (child > 0) {
        int st = 0;
        (void)waitpid(child, &st, 0);
    }

    uint64_t wall_us = now_us_mono() - t_start;
    printf("WALL_MS %.1f LOOPS %d ON_CPU_SAMPLES %u\n", wall_us / 1000.0, iter, active_samples);
    qsort(tstats, (size_t)n_tstats, sizeof(struct th_stat), cmp_th);
    printf("=== THREAD CPU ===\n");
    for (int i = 0; i < n_tstats; i++) {
        uint64_t delta = tstats[i].last_us - tstats[i].first_us;
        if (delta > 500ULL || tstats[i].samples > 0u) {
            printf("THR tid=0x%llx cpu_ms=%6.1f on_cpu=%4u name='%s'\n",
                   (unsigned long long)tstats[i].tid, delta / 1000.0, tstats[i].samples, tstats[i].name);
        }
    }
    qsort(self_pc, MAX_PC_BUCKETS, sizeof(struct pc_bucket), cmp_pc);
    printf("=== TOP SELF PC ===\n");
    for (int i = 0; i < 20 && self_pc[i].count > 0u; i++) {
        printf("SELF %4u 0x%llx\n", self_pc[i].count, (unsigned long long)self_pc[i].addr);
    }
    qsort(incl_pc, MAX_PC_BUCKETS, sizeof(struct pc_bucket), cmp_pc);
    printf("=== TOP INCLUSIVE PC ===\n");
    for (int i = 0; i < 25 && incl_pc[i].count > 0u; i++) {
        printf("INCL %4u 0x%llx\n", incl_pc[i].count, (unsigned long long)incl_pc[i].addr);
    }
    return 0;
}
