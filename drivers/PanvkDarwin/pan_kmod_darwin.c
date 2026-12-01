/*
 * Native Darwin (iPadOS 27 / XNU) KMD backend for Mesa PanVK v13 (Immortalis-G925 MC16).
 *
 * Bridges PanVK's pan_kmod_ops, Panthor CSF IOCTLs (GROUP_CREATE/DESTROY/SUBMIT/GET_STATE,
 * TILER_HEAP_CREATE/DESTROY), and util_sync_provider directly to XringMaliCsf / AGXAccelerator
 * via IOKit IOUserClient ('AG' open type 0x4147 + automatic 'NTNL' sandbox tunnel probe) and
 * XringMaliCsfABI.h v2. Zero libdrm dependency.
 *
 * SPDX-License-Identifier: MIT
 */

#include <dlfcn.h>
#include <errno.h>
#include <IOKit/IOReturn.h>
#include <mach/mach.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "drm-uapi/drm.h"
#include "drm-uapi/panthor_drm.h"

#include "util/log.h"
#include "util/macros.h"
#include "util/os_time.h"
#include "util/simple_mtx.h"
#include "util/u_atomic.h"
#include "util/u_sync_provider.h"

#include "pan_kmod.h"
#include "pan_kmod_backend.h"
#include "panthor_kmod.h"
#include "XringMaliCsfABI.h"

/* ---------------- IOKit dynamic bindings (avoid static IOKit.framework dep) ---------------- */

typedef uint32_t darwin_io_object_t;
typedef darwin_io_object_t darwin_io_service_t;
typedef darwin_io_object_t darwin_io_connect_t;
typedef void *darwin_cf_dict_t;

enum {
   DARWIN_IOMAP_ANYWHERE      = 0x00000001u,
   DARWIN_IOMAP_WRITE_COMBINE = 0x00000400u, /* kIOMapWriteCombineCache (4 << 8) */
};

struct darwin_iokit_vtbl {
   pthread_once_t once;
   void *lib;
   darwin_cf_dict_t (*IOServiceMatching)(const char *name);
   darwin_io_service_t (*IOServiceGetMatchingService)(mach_port_t main_port,
                                                      darwin_cf_dict_t matching);
   kern_return_t (*IOServiceOpen)(darwin_io_service_t service, task_port_t task,
                                  uint32_t type, darwin_io_connect_t *connect);
   kern_return_t (*IOServiceClose)(darwin_io_connect_t connect);
   kern_return_t (*IOObjectRelease)(darwin_io_object_t obj);
   kern_return_t (*IOConnectCallStructMethod)(darwin_io_connect_t conn,
                                              uint32_t selector,
                                              const void *in_struct,
                                              size_t in_size,
                                              void *out_struct,
                                              size_t *out_size);
   kern_return_t (*IOConnectMapMemory64)(darwin_io_connect_t conn,
                                         uint32_t memory_type,
                                         task_port_t into_task,
                                         mach_vm_address_t *at_addr,
                                         mach_vm_size_t *of_size,
                                         uint32_t options);
   kern_return_t (*IOConnectUnmapMemory64)(darwin_io_connect_t conn,
                                           uint32_t memory_type,
                                           task_port_t from_task,
                                           mach_vm_address_t at_addr);
};

static struct darwin_iokit_vtbl g_iokit = { .once = PTHREAD_ONCE_INIT };

static void
darwin_iokit_load_once(void)
{
   void *lib = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit",
                      RTLD_NOW | RTLD_LOCAL);
   if (!lib) {
      mesa_loge("pan_kmod_darwin: failed to dlopen IOKit");
      return;
   }
   g_iokit.lib = lib;
   g_iokit.IOServiceMatching = dlsym(lib, "IOServiceMatching");
   g_iokit.IOServiceGetMatchingService = dlsym(lib, "IOServiceGetMatchingService");
   g_iokit.IOServiceOpen = dlsym(lib, "IOServiceOpen");
   g_iokit.IOServiceClose = dlsym(lib, "IOServiceClose");
   g_iokit.IOObjectRelease = dlsym(lib, "IOObjectRelease");
   g_iokit.IOConnectCallStructMethod = dlsym(lib, "IOConnectCallStructMethod");
   g_iokit.IOConnectMapMemory64 = dlsym(lib, "IOConnectMapMemory64");
   g_iokit.IOConnectUnmapMemory64 = dlsym(lib, "IOConnectUnmapMemory64");
}

static bool
darwin_iokit_ready(void)
{
   pthread_once(&g_iokit.once, darwin_iokit_load_once);
   return g_iokit.IOServiceMatching && g_iokit.IOServiceGetMatchingService &&
          g_iokit.IOServiceOpen && g_iokit.IOServiceClose &&
          g_iokit.IOObjectRelease && g_iokit.IOConnectCallStructMethod &&
          g_iokit.IOConnectMapMemory64 && g_iokit.IOConnectUnmapMemory64;
}

/* ---------------- Hardware fence & Syncobj model ---------------- */

#define PAN_DARWIN_MAX_GROUPS 64
#define PAN_DARWIN_MAX_FENCE_DEPS 8
#define PAN_DARWIN_MAX_DEVS 64
#define PAN_DARWIN_FD_BASE 0x40000

struct pan_darwin_fence_dep {
   uint64_t group_id;
   uint32_t subqueue;
   uint64_t seq;
};

struct pan_darwin_fence {
   int32_t refcnt;
   int32_t host_synced;
   uint32_t dep_count;
   struct pan_darwin_fence_dep deps[PAN_DARWIN_MAX_FENCE_DEPS];
};

struct pan_darwin_sync_point {
   uint64_t point;
   struct pan_darwin_fence *fence;
};

struct pan_darwin_syncobj {
   bool active;
   bool binary_has_payload;
   struct pan_darwin_fence *binary_fence; /* NULL => immediately signaled when binary_has_payload */
   struct pan_darwin_sync_point *points;
   uint32_t point_count;
   uint32_t point_cap;
};

struct pan_darwin_group {
   bool active;
   uint64_t group_id;
   uint32_t subqueue_count;
   uint32_t fence_token;
   volatile uint64_t *fence_va;
   uint64_t fence_bytes;
   uint64_t last_fence[XRING_MALI_GROUP_MAX_SUBQUEUES];
};

struct pan_darwin_kmod_dev;

struct pan_darwin_sync_table {
   int32_t refcnt;
   struct pan_darwin_kmod_dev *dev;
   pthread_mutex_t lock;
   pthread_cond_t cond;
   struct pan_darwin_syncobj *objs;
   uint32_t cap;
};

struct pan_darwin_sync_provider {
   struct util_sync_provider base;
   struct pan_darwin_sync_table *table;
};

struct pan_darwin_kmod_dev {
   struct pan_kmod_dev base;
   darwin_io_connect_t conn;
   bool use_tunnel;
   uint32_t tunnel_selector;
   XringMaliAbiDeviceInfo abi_info;
   struct drm_panthor_csif_info csif_info;

   pthread_mutex_t group_lock;
   struct pan_darwin_group groups[PAN_DARWIN_MAX_GROUPS];
   int32_t host_import_count;

   struct pan_darwin_sync_table *sync_table;
};

struct pan_darwin_kmod_bo {
   struct pan_kmod_bo base;
   uint64_t kmd_handle;
   simple_mtx_t map_lock;
   uint32_t map_token;
   uint32_t map_refcnt;
   void *cpu_addr;
   uint64_t cpu_size;
   bool is_host_import;
};

struct pan_darwin_kmod_vm {
   struct pan_kmod_vm base;
};

const struct pan_kmod_ops pan_darwin_kmod_ops;

/* ---------------- Synthetic FD table (maps dev->drm_fd -> pan_darwin_kmod_dev) ---------------- */

static pthread_mutex_t g_dev_table_lock = PTHREAD_MUTEX_INITIALIZER;
static struct pan_darwin_kmod_dev *g_dev_table[PAN_DARWIN_MAX_DEVS];

static int
darwin_dev_register(struct pan_darwin_kmod_dev *ddev)
{
   pthread_mutex_lock(&g_dev_table_lock);
   int fd = -1;
   for (int i = 0; i < PAN_DARWIN_MAX_DEVS; i++) {
      if (!g_dev_table[i]) {
         g_dev_table[i] = ddev;
         fd = PAN_DARWIN_FD_BASE + i;
         break;
      }
   }
   pthread_mutex_unlock(&g_dev_table_lock);
   return fd;
}

static void
darwin_dev_unregister(int fd)
{
   int idx = fd - PAN_DARWIN_FD_BASE;
   if (idx < 0 || idx >= PAN_DARWIN_MAX_DEVS)
      return;
   pthread_mutex_lock(&g_dev_table_lock);
   g_dev_table[idx] = NULL;
   pthread_mutex_unlock(&g_dev_table_lock);
}

static struct pan_darwin_kmod_dev *
darwin_dev_from_fd(int fd)
{
   int idx = fd - PAN_DARWIN_FD_BASE;
   if (idx < 0 || idx >= PAN_DARWIN_MAX_DEVS)
      return NULL;
   pthread_mutex_lock(&g_dev_table_lock);
   struct pan_darwin_kmod_dev *ddev = g_dev_table[idx];
   pthread_mutex_unlock(&g_dev_table_lock);
   return ddev;
}

/* ---------------- Low-level Mali KMD wire call (direct or NTNL tunnel) ---------------- */

static kern_return_t
mali_call(const struct pan_darwin_kmod_dev *ddev, uint32_t method,
          const void *in_buf, size_t in_len, void *out_buf, size_t *out_len)
{
   size_t out_sz = out_len ? *out_len : 0;
   if (ddev->use_tunnel) {
      uint8_t stack_buf[256];
      uint8_t *buf = stack_buf;
      size_t total = 8u + in_len;
      if (total > sizeof(stack_buf)) {
         buf = malloc(total);
         if (!buf)
            return KERN_RESOURCE_SHORTAGE;
      }
      uint32_t hdr[2] = { XRING_MALI_TUNNEL_MAGIC, method };
      memcpy(buf, hdr, 8u);
      if (in_len && in_buf)
         memcpy(buf + 8u, in_buf, in_len);
      kern_return_t kr = g_iokit.IOConnectCallStructMethod(
         ddev->conn, ddev->tunnel_selector, buf, total, out_buf,
         out_len ? &out_sz : NULL);
      if (buf != stack_buf)
         free(buf);
      if (out_len)
         *out_len = out_sz;
      return kr;
   }
   kern_return_t kr = g_iokit.IOConnectCallStructMethod(
      ddev->conn, method, in_buf, in_len, out_buf, out_len ? &out_sz : NULL);
   if (out_len)
      *out_len = out_sz;
   return kr;
}

/* ---------------- Fence helpers ---------------- */

static struct pan_darwin_fence *
fence_create_dep(uint64_t group_id, uint32_t subq, uint64_t seq)
{
   if (seq == 0)
      return NULL; /* NULL means already signaled */
   struct pan_darwin_fence *f = calloc(1, sizeof(*f));
   if (!f)
      return NULL;
   p_atomic_set(&f->refcnt, 1);
   f->dep_count = 1;
   f->deps[0] = (struct pan_darwin_fence_dep){
      .group_id = group_id,
      .subqueue = subq,
      .seq = seq,
   };
   return f;
}

static struct pan_darwin_fence *
fence_ref(struct pan_darwin_fence *f)
{
   if (f)
      p_atomic_inc(&f->refcnt);
   return f;
}

static void
fence_unref(struct pan_darwin_fence *f)
{
   if (f && p_atomic_dec_zero(&f->refcnt))
      free(f);
}

static void
fence_add_dep(struct pan_darwin_fence *dst, uint64_t group_id, uint32_t subq,
              uint64_t seq)
{
   if (!dst || seq == 0)
      return;
   for (uint32_t i = 0; i < dst->dep_count; i++) {
      if (dst->deps[i].group_id == group_id && dst->deps[i].subqueue == subq) {
         if (seq > dst->deps[i].seq)
            dst->deps[i].seq = seq;
         return;
      }
   }
   if (dst->dep_count < PAN_DARWIN_MAX_FENCE_DEPS) {
      dst->deps[dst->dep_count++] = (struct pan_darwin_fence_dep){
         .group_id = group_id,
         .subqueue = subq,
         .seq = seq,
      };
   }
}

static struct pan_darwin_fence *
fence_merge(struct pan_darwin_fence *a, struct pan_darwin_fence *b)
{
   if (!a)
      return fence_ref(b);
   if (!b)
      return fence_ref(a);
   struct pan_darwin_fence *m = calloc(1, sizeof(*m));
   if (!m)
      return fence_ref(a);
   p_atomic_set(&m->refcnt, 1);
   for (uint32_t i = 0; i < a->dep_count; i++)
      fence_add_dep(m, a->deps[i].group_id, a->deps[i].subqueue, a->deps[i].seq);
   for (uint32_t i = 0; i < b->dep_count; i++)
      fence_add_dep(m, b->deps[i].group_id, b->deps[i].subqueue, b->deps[i].seq);
   return m;
}

static struct pan_darwin_group *
darwin_find_group_locked(struct pan_darwin_kmod_dev *ddev, uint64_t group_id)
{
   for (int i = 0; i < PAN_DARWIN_MAX_GROUPS; i++) {
      if (ddev->groups[i].active && ddev->groups[i].group_id == group_id)
         return &ddev->groups[i];
   }
   return NULL;
}

static kern_return_t
darwin_flush_host_imports(struct pan_darwin_kmod_dev *ddev,
                          const struct pan_darwin_fence_dep *dep)
{
   /* Fast-path zero-timeout GROUP_WAIT on an already-completed fence enters EL1 doGroupWait(),
    * which runs syncAllHostImportedBos() (Invalidate/Flush PoC D-cache for CPU WB IOSurfaces). */
   XringMaliAbiGroupWait req = {
      .group_id = dep->group_id,
      .fence = 0,
      .timeout_ns = 0,
      .subqueue_idx = dep->subqueue,
   };
   XringMaliAbiGroupWaitReply rep = {0};
   size_t rep_sz = sizeof(rep);
   return mali_call(ddev, XRING_MALI_METHOD_GROUP_WAIT, &req, sizeof(req), &rep, &rep_sz);
}

static void
darwin_sync_host_imports_once(struct pan_darwin_kmod_dev *ddev,
                              struct pan_darwin_fence *f)
{
   if (!f || f->dep_count == 0 || p_atomic_read(&ddev->host_import_count) <= 0 ||
       p_atomic_read(&f->host_synced))
      return;
   if (darwin_flush_host_imports(ddev, &f->deps[0]) == KERN_SUCCESS)
      p_atomic_set(&f->host_synced, 1);
}

static bool
darwin_fence_has_completed_locked(struct pan_darwin_kmod_dev *ddev,
                                   const struct pan_darwin_fence *f,
                                   const struct pan_darwin_fence_dep **live_dep)
{
   if (!f)
      return true;
   const struct pan_darwin_fence_dep *first = NULL;
   for (uint32_t i = 0; i < f->dep_count; i++) {
      const struct pan_darwin_fence_dep *dep = &f->deps[i];
      struct pan_darwin_group *g = darwin_find_group_locked(ddev, dep->group_id);
      if (!g || !g->fence_va || dep->subqueue >= g->subqueue_count)
         continue;
      if (g->fence_va[dep->subqueue * XRING_MALI_FENCE_SLOT_QWORDS] < dep->seq)
         return false;
      if (!first)
         first = dep;
   }
   if (live_dep)
      *live_dep = first;
   return true;
}

static bool
darwin_fence_is_signaled(struct pan_darwin_kmod_dev *ddev,
                         struct pan_darwin_fence *f)
{
   if (!f || f->dep_count == 0)
      return true;
   pthread_mutex_lock(&ddev->group_lock);
   bool done = darwin_fence_has_completed_locked(ddev, f, NULL);
   pthread_mutex_unlock(&ddev->group_lock);
   if (done)
      darwin_sync_host_imports_once(ddev, f);
   return done;
}

static int
darwin_fence_wait_abs(struct pan_darwin_kmod_dev *ddev,
                      struct pan_darwin_fence *f,
                      int64_t abs_timeout_nsec)
{
   if (!f || f->dep_count == 0)
      return 0;
   if (darwin_fence_is_signaled(ddev, f))
      return 0;

   bool called_kernel_wait = false;
   for (uint32_t i = 0; i < f->dep_count; i++) {
      uint64_t group_id = f->deps[i].group_id;
      uint32_t subq = f->deps[i].subqueue;
      uint64_t seq = f->deps[i].seq;

      /* Quick WC poll check before syscall */
      pthread_mutex_lock(&ddev->group_lock);
      struct pan_darwin_group *g = darwin_find_group_locked(ddev, group_id);
      bool already = (!g || !g->fence_va || subq >= g->subqueue_count ||
                      g->fence_va[subq * XRING_MALI_FENCE_SLOT_QWORDS] >= seq);
      pthread_mutex_unlock(&ddev->group_lock);
      if (already)
         continue;

      int64_t now = os_time_get_nano();
      if (abs_timeout_nsec <= now) {
         errno = ETIME;
         return -1;
      }
      uint64_t rel_ns;
      if (abs_timeout_nsec == INT64_MAX)
         rel_ns = 5000000000ULL; /* 5 s bounded wait per call */
      else
         rel_ns = (uint64_t)(abs_timeout_nsec - now);

      XringMaliAbiGroupWait req = {
         .group_id = group_id,
         .fence = seq,
         .timeout_ns = rel_ns,
         .subqueue_idx = subq,
      };
      XringMaliAbiGroupWaitReply rep = {0};
      size_t rep_sz = sizeof(rep);
      kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_GROUP_WAIT,
                                   &req, sizeof(req), &rep, &rep_sz);
      if (kr != KERN_SUCCESS) {
         /* GROUP_WAIT returns an IOReturn from the user client. */
         if (kr == kIOReturnTimeout || kr == KERN_OPERATION_TIMED_OUT) {
            errno = ETIME;
            return -1;
         }
         errno = EIO;
         return -1;
      }
      if (rep.completed_fence < seq) {
         errno = ETIME;
         return -1;
      }
      called_kernel_wait = true;
   }
   if (called_kernel_wait)
      p_atomic_set(&f->host_synced, 1);
   else
      darwin_sync_host_imports_once(ddev, f);
   return 0;
}

/* ---------------- Syncobj table (binary + timeline) ---------------- */

static struct pan_darwin_sync_table *
sync_table_create(struct pan_darwin_kmod_dev *dev)
{
   struct pan_darwin_sync_table *t = calloc(1, sizeof(*t));
   if (!t)
      return NULL;
   p_atomic_set(&t->refcnt, 1);
   t->dev = dev;
   pthread_mutex_init(&t->lock, NULL);
   pthread_cond_init(&t->cond, NULL);
   t->cap = 64;
   t->objs = calloc(t->cap, sizeof(*t->objs));
   if (!t->objs) {
      free(t);
      return NULL;
   }
   return t;
}

static void
syncobj_clear_locked(struct pan_darwin_syncobj *s)
{
   fence_unref(s->binary_fence);
   s->binary_fence = NULL;
   s->binary_has_payload = false;
   for (uint32_t i = 0; i < s->point_count; i++)
      fence_unref(s->points[i].fence);
   free(s->points);
   s->points = NULL;
   s->point_count = 0;
   s->point_cap = 0;
}

static void
sync_table_unref(struct pan_darwin_sync_table *t)
{
   if (!t || !p_atomic_dec_zero(&t->refcnt))
      return;
   pthread_mutex_lock(&t->lock);
   for (uint32_t i = 0; i < t->cap; i++) {
      if (t->objs[i].active) {
         syncobj_clear_locked(&t->objs[i]);
         t->objs[i].active = false;
      }
   }
   free(t->objs);
   pthread_mutex_unlock(&t->lock);
   pthread_cond_destroy(&t->cond);
   pthread_mutex_destroy(&t->lock);
   free(t);
}

static struct pan_darwin_syncobj *
syncobj_get_locked(struct pan_darwin_sync_table *t, uint32_t handle)
{
   if (handle == 0 || handle >= t->cap)
      return NULL;
   if (!t->objs[handle].active)
      return NULL;
   return &t->objs[handle];
}

static int
syncobj_add_point_locked(struct pan_darwin_syncobj *s, uint64_t point,
                         struct pan_darwin_fence *fence)
{
   if (point == 0) {
      fence_unref(s->binary_fence);
      s->binary_fence = fence_ref(fence);
      s->binary_has_payload = true;
      return 0;
   }
   /* Update existing point if present, merging fences */
   for (uint32_t i = 0; i < s->point_count; i++) {
      if (s->points[i].point == point) {
         struct pan_darwin_fence *merged = fence_merge(s->points[i].fence, fence);
         fence_unref(s->points[i].fence);
         s->points[i].fence = merged;
         return 0;
      }
   }
   if (s->point_count == s->point_cap) {
      uint32_t ncap = s->point_cap ? s->point_cap * 2 : 8;
      struct pan_darwin_sync_point *np =
         realloc(s->points, ncap * sizeof(*np));
      if (!np)
         return -ENOMEM;
      s->points = np;
      s->point_cap = ncap;
   }
   /* Insert sorted ascending by point */
   uint32_t pos = s->point_count;
   while (pos > 0 && s->points[pos - 1].point > point) {
      s->points[pos] = s->points[pos - 1];
      pos--;
   }
   s->points[pos].point = point;
   s->points[pos].fence = fence_ref(fence);
   s->point_count++;
   return 0;
}

/* Query the completed prefix and prune old signaled points, keeping the latest value. */
static int
syncobj_query_completed_locked(struct pan_darwin_kmod_dev *dev,
                               struct pan_darwin_syncobj *s, uint64_t *value)
{
   uint32_t completed = 0;
   const struct pan_darwin_fence_dep *sync_dep = NULL;
   pthread_mutex_lock(&dev->group_lock);
   for (; completed < s->point_count; completed++) {
      struct pan_darwin_fence *f = s->points[completed].fence;
      const struct pan_darwin_fence_dep *live_dep = NULL;
      if (!darwin_fence_has_completed_locked(dev, f, &live_dep))
         break;
      if (!sync_dep && live_dep && !p_atomic_read(&f->host_synced))
         sync_dep = live_dep;
   }

   /* One GROUP_WAIT syncs all writable imports on this client. Read the whole
    * completed prefix first so that one sync covers every point we publish. */
   bool needs_sync = sync_dep && p_atomic_read(&dev->host_import_count) > 0;
   kern_return_t kr = needs_sync ? darwin_flush_host_imports(dev, sync_dep) : KERN_SUCCESS;
   pthread_mutex_unlock(&dev->group_lock);
   if (kr != KERN_SUCCESS) {
      errno = EIO;
      return -1;
   }

   *value = completed ? s->points[completed - 1].point : 0;
   bool prune = s->point_count > 4 && completed;
   for (uint32_t i = 0; i < completed; i++) {
      struct pan_darwin_fence *f = s->points[i].fence;
      if (needs_sync && f)
         p_atomic_set(&f->host_synced, 1);
      /* The completed payload can be released after a successful host sync.
       * Keep the point value so later waits and transfers still see it. */
      if (prune || needs_sync) {
         fence_unref(f);
         s->points[i].fence = NULL;
      }
   }
   if (prune && completed > 1) {
      uint32_t floor = completed - 1;
      uint32_t keep = s->point_count - floor;
      memmove(s->points, &s->points[floor], keep * sizeof(*s->points));
      s->point_count = keep;
   }
   return 0;
}

/* Find fence covering >= point; returns true if point is materialized (submitted) */
static bool
syncobj_find_fence_locked(struct pan_darwin_syncobj *s, uint64_t point,
                          struct pan_darwin_fence **out_fence)
{
   if (point == 0) {
      if (!s->binary_has_payload && s->point_count > 0) {
         /* Timeline syncobj queried with point 0: merge all points */
         struct pan_darwin_fence *m = NULL;
         for (uint32_t i = 0; i < s->point_count; i++) {
            struct pan_darwin_fence *next = fence_merge(m, s->points[i].fence);
            fence_unref(m);
            m = next;
         }
         *out_fence = m;
         return true;
      }
      if (!s->binary_has_payload) {
         *out_fence = NULL;
         return false;
      }
      *out_fence = fence_ref(s->binary_fence);
      return true;
   }

   /* Timeline lookup: find smallest submitted point >= requested point */
   for (uint32_t i = 0; i < s->point_count; i++) {
      if (s->points[i].point >= point) {
         /* Merge fences up to and including i so out-of-order subqueues all complete */
         struct pan_darwin_fence *m = NULL;
         for (uint32_t j = 0; j <= i; j++) {
            struct pan_darwin_fence *next = fence_merge(m, s->points[j].fence);
            fence_unref(m);
            m = next;
         }
         *out_fence = m;
         return true;
      }
   }
   *out_fence = NULL;
   return false;
}

static void
darwin_cond_timedwait_mono(pthread_cond_t *cond, pthread_mutex_t *lock,
                           int64_t abs_mono_ns)
{
   struct timespec rt;
   clock_gettime(CLOCK_REALTIME, &rt);
   int64_t now_mono = os_time_get_nano();
   int64_t delta = (abs_mono_ns == INT64_MAX) ? 50000000LL : (abs_mono_ns - now_mono);
   if (delta <= 0)
      return;
   if (delta > 50000000LL)
      delta = 50000000LL; /* cap to 50 ms so GPU fence completions are rechecked */
   uint64_t total_ns = (uint64_t)rt.tv_nsec + (uint64_t)delta;
   rt.tv_sec += (time_t)(total_ns / 1000000000ULL);
   rt.tv_nsec = (long)(total_ns % 1000000000ULL);
   pthread_cond_timedwait(cond, lock, &rt);
}

/* ---------------- util_sync_provider implementation ---------------- */

static struct pan_darwin_sync_table *
sync_prov_table(struct util_sync_provider *p)
{
   return ((struct pan_darwin_sync_provider *)p)->table;
}

static int
darwin_sync_create(struct util_sync_provider *p, uint32_t flags, uint32_t *handle)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   uint32_t found = 0;
   for (uint32_t i = 1; i < t->cap; i++) {
      if (!t->objs[i].active) {
         found = i;
         break;
      }
   }
   if (!found) {
      uint32_t ncap = t->cap * 2;
      struct pan_darwin_syncobj *no = calloc(ncap, sizeof(*no));
      if (!no) {
         pthread_mutex_unlock(&t->lock);
         errno = ENOMEM;
         return -1;
      }
      memcpy(no, t->objs, t->cap * sizeof(*no));
      free(t->objs);
      found = t->cap;
      t->objs = no;
      t->cap = ncap;
   }
   memset(&t->objs[found], 0, sizeof(t->objs[found]));
   t->objs[found].active = true;
   if (flags & DRM_SYNCOBJ_CREATE_SIGNALED) {
      t->objs[found].binary_has_payload = true;
      t->objs[found].binary_fence = NULL;
   }
   *handle = found;
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_destroy(struct util_sync_provider *p, uint32_t handle)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   struct pan_darwin_syncobj *s = syncobj_get_locked(t, handle);
   if (s) {
      syncobj_clear_locked(s);
      s->active = false;
   }
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_reset(struct util_sync_provider *p, const uint32_t *handles,
                  uint32_t count)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   for (uint32_t i = 0; i < count; i++) {
      struct pan_darwin_syncobj *s = syncobj_get_locked(t, handles[i]);
      if (s)
         syncobj_clear_locked(s);
   }
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_signal(struct util_sync_provider *p, const uint32_t *handles,
                   uint32_t count)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   for (uint32_t i = 0; i < count; i++) {
      struct pan_darwin_syncobj *s = syncobj_get_locked(t, handles[i]);
      if (s)
         syncobj_add_point_locked(s, 0, NULL);
   }
   pthread_cond_broadcast(&t->cond);
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_timeline_signal(struct util_sync_provider *p,
                            const uint32_t *handles, uint64_t *points,
                            uint32_t count)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   for (uint32_t i = 0; i < count; i++) {
      struct pan_darwin_syncobj *s = syncobj_get_locked(t, handles[i]);
      if (s)
         syncobj_add_point_locked(s, points[i], NULL);
   }
   pthread_cond_broadcast(&t->cond);
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_wait_common(struct pan_darwin_sync_table *t, uint32_t *handles,
                        uint64_t *points, unsigned num_handles,
                        int64_t timeout_nsec, unsigned flags,
                        uint32_t *first_signaled)
{
   const bool wait_all = (flags & DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL) != 0;
   const bool wait_for_submit = (flags & DRM_SYNCOBJ_WAIT_FLAGS_WAIT_FOR_SUBMIT) != 0;
   const bool wait_available = (flags & DRM_SYNCOBJ_WAIT_FLAGS_WAIT_AVAILABLE) != 0;

   if (num_handles == 0)
      return 0;

   for (;;) {
      struct pan_darwin_fence *pending_fences[32];
      uint32_t pending_count = 0;
      uint32_t ready_count = 0;
      uint32_t missing_count = 0;
      uint32_t first_ready = 0;
      bool have_first = false;

      pthread_mutex_lock(&t->lock);
      for (unsigned i = 0; i < num_handles; i++) {
         struct pan_darwin_syncobj *s = syncobj_get_locked(t, handles[i]);
         if (!s) {
            pthread_mutex_unlock(&t->lock);
            errno = ENOENT;
            return -1;
         }
         uint64_t pt = points ? points[i] : 0;
         struct pan_darwin_fence *f = NULL;
         bool submitted = syncobj_find_fence_locked(s, pt, &f);
         if (!submitted) {
            missing_count++;
            continue;
         }
         if (wait_available || darwin_fence_is_signaled(t->dev, f)) {
            fence_unref(f);
            ready_count++;
            if (!have_first) {
               first_ready = i;
               have_first = true;
            }
            if (!wait_all)
               break;
         } else {
            if (pending_count < ARRAY_SIZE(pending_fences))
               pending_fences[pending_count++] = f;
            else
               fence_unref(f);
         }
      }

      if ((wait_all && ready_count == num_handles) || (!wait_all && have_first)) {
         pthread_mutex_unlock(&t->lock);
         for (uint32_t i = 0; i < pending_count; i++)
            fence_unref(pending_fences[i]);
         if (first_signaled)
            *first_signaled = first_ready;
         return 0;
      }

      if (missing_count && !wait_for_submit &&
          (wait_all || pending_count == 0)) {
         pthread_mutex_unlock(&t->lock);
         for (uint32_t i = 0; i < pending_count; i++)
            fence_unref(pending_fences[i]);
         errno = EINVAL;
         return -1;
      }

      int64_t now = os_time_get_nano();
      if (timeout_nsec <= now) {
         pthread_mutex_unlock(&t->lock);
         for (uint32_t i = 0; i < pending_count; i++)
            fence_unref(pending_fences[i]);
         errno = ETIME;
         return -1;
      }

      if (pending_count == 0) {
         /* Waiting for a CPU signal or future submit */
         darwin_cond_timedwait_mono(&t->cond, &t->lock, timeout_nsec);
         pthread_mutex_unlock(&t->lock);
         continue;
      }

      pthread_mutex_unlock(&t->lock);

      /* Wait on hardware GPU fences outside sync table lock */
      if (wait_all) {
         int wret = 0;
         for (uint32_t i = 0; i < pending_count; i++) {
            if (wret == 0)
               wret = darwin_fence_wait_abs(t->dev, pending_fences[i], timeout_nsec);
            fence_unref(pending_fences[i]);
         }
         if (wret != 0)
            return wret;
         /* Every submitted fence was checked or waited above. Looking them up
          * again can rebuild a merged fence and repeat its cache maintenance. */
         if (ready_count + pending_count == num_handles) {
            if (first_signaled)
               *first_signaled = 0;
            return 0;
         }
      } else {
         /* WAIT_ANY with pending GPU fences: wait short slices and re-check all */
         int64_t slice = os_time_get_nano() + 2000000LL; /* 2 ms */
         if (slice > timeout_nsec)
            slice = timeout_nsec;
         int wret = darwin_fence_wait_abs(t->dev, pending_fences[0], slice);
         int saved_errno = errno;
         for (uint32_t i = 0; i < pending_count; i++)
            fence_unref(pending_fences[i]);
         if (wret != 0 && saved_errno != ETIME) {
            errno = saved_errno;
            return wret;
         }
      }
   }
}

static int
darwin_sync_wait(struct util_sync_provider *p, uint32_t *handles,
                 unsigned num_handles, int64_t timeout_nsec, unsigned flags,
                 uint32_t *first_signaled)
{
   return darwin_sync_wait_common(sync_prov_table(p), handles, NULL, num_handles,
                                  timeout_nsec, flags, first_signaled);
}

static int
darwin_sync_timeline_wait(struct util_sync_provider *p, uint32_t *handles,
                          uint64_t *points, unsigned num_handles,
                          int64_t timeout_nsec, unsigned flags,
                          uint32_t *first_signaled)
{
   return darwin_sync_wait_common(sync_prov_table(p), handles, points, num_handles,
                                  timeout_nsec, flags, first_signaled);
}

static int
darwin_sync_query(struct util_sync_provider *p, uint32_t *handles,
                  uint64_t *points, uint32_t count, uint32_t flags)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   const bool last_submitted =
      (flags & DRM_SYNCOBJ_QUERY_FLAGS_LAST_SUBMITTED) != 0;

   pthread_mutex_lock(&t->lock);
   for (uint32_t i = 0; i < count; i++) {
      struct pan_darwin_syncobj *s = syncobj_get_locked(t, handles[i]);
      if (!s) {
         pthread_mutex_unlock(&t->lock);
         errno = ENOENT;
         return -1;
      }
      uint64_t val = 0;
      if (last_submitted) {
         if (s->point_count > 0)
            val = s->points[s->point_count - 1].point;
      } else if (syncobj_query_completed_locked(t->dev, s, &val)) {
         pthread_mutex_unlock(&t->lock);
         return -1;
      }
      points[i] = val;
   }
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_transfer(struct util_sync_provider *p, uint32_t dst_handle,
                     uint64_t dst_point, uint32_t src_handle,
                     uint64_t src_point, uint32_t flags)
{
   (void)flags;
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   pthread_mutex_lock(&t->lock);
   struct pan_darwin_syncobj *src = syncobj_get_locked(t, src_handle);
   struct pan_darwin_syncobj *dst = syncobj_get_locked(t, dst_handle);
   if (!src || !dst) {
      pthread_mutex_unlock(&t->lock);
      errno = ENOENT;
      return -1;
   }
   struct pan_darwin_fence *f = NULL;
   bool submitted = syncobj_find_fence_locked(src, src_point, &f);
   if (submitted) {
      syncobj_add_point_locked(dst, dst_point, f);
      fence_unref(f);
      pthread_cond_broadcast(&t->cond);
   }
   pthread_mutex_unlock(&t->lock);
   return 0;
}

static int
darwin_sync_unsupported_fd(struct util_sync_provider *p, uint32_t handle, int *fd)
{
   (void)p; (void)handle; (void)fd;
   errno = ENOTSUP;
   return -1;
}

static int
darwin_sync_unsupported_import(struct util_sync_provider *p, int fd, uint32_t *h)
{
   (void)p; (void)fd; (void)h;
   errno = ENOTSUP;
   return -1;
}

static int
darwin_sync_unsupported_syncfile(struct util_sync_provider *p, uint32_t h, int fd)
{
   (void)p; (void)h; (void)fd;
   errno = ENOTSUP;
   return -1;
}

static struct util_sync_provider *darwin_sync_provider_from_table(
   struct pan_darwin_sync_table *table);

static struct util_sync_provider *
darwin_sync_clone(struct util_sync_provider *p)
{
   struct pan_darwin_sync_table *t = sync_prov_table(p);
   p_atomic_inc(&t->refcnt);
   return darwin_sync_provider_from_table(t);
}

static void
darwin_sync_finalize(struct util_sync_provider *p)
{
   struct pan_darwin_sync_provider *dp = (struct pan_darwin_sync_provider *)p;
   sync_table_unref(dp->table);
   free(dp);
}

static struct util_sync_provider *
darwin_sync_provider_from_table(struct pan_darwin_sync_table *table)
{
   struct pan_darwin_sync_provider *dp = calloc(1, sizeof(*dp));
   if (!dp)
      return NULL;
   dp->table = table;
   dp->base = (struct util_sync_provider){
      .create = darwin_sync_create,
      .destroy = darwin_sync_destroy,
      .handle_to_fd = darwin_sync_unsupported_fd,
      .fd_to_handle = darwin_sync_unsupported_import,
      .import_sync_file = darwin_sync_unsupported_syncfile,
      .export_sync_file = darwin_sync_unsupported_fd,
      .wait = darwin_sync_wait,
      .reset = darwin_sync_reset,
      .signal = darwin_sync_signal,
      .timeline_signal = darwin_sync_timeline_signal,
      .timeline_wait = darwin_sync_timeline_wait,
      .query = darwin_sync_query,
      .transfer = darwin_sync_transfer,
      .finalize = darwin_sync_finalize,
      .clone = darwin_sync_clone,
   };
   return &dp->base;
}

/* ---------------- Panthor IOCTL bridge (called by panvk_vX_gpu_queue.c) ---------------- */

static int
darwin_ioctl_group_create(struct pan_darwin_kmod_dev *ddev,
                          struct drm_panthor_group_create *gc)
{
   uint32_t qcount = gc->queues.count;
   if (qcount == 0 || qcount > XRING_MALI_GROUP_MAX_SUBQUEUES) {
      errno = EINVAL;
      return -1;
   }
   const struct drm_panthor_queue_create *qs =
      (const struct drm_panthor_queue_create *)(uintptr_t)gc->queues.array;
   uint32_t ring_bytes = (qs && qs[0].ringbuf_size) ? qs[0].ringbuf_size : 65536u;

   XringMaliAbiGroupCreate req = {
      .subqueue_count = qcount,
      .priority = gc->priority,
      .compute_core_mask = gc->compute_core_mask,
      .fragment_core_mask = gc->fragment_core_mask,
      .tiler_core_mask = gc->tiler_core_mask,
      .max_compute_cores = gc->max_compute_cores,
      .max_fragment_cores = gc->max_fragment_cores,
      .max_tiler_cores = gc->max_tiler_cores,
      .ring_bytes = ring_bytes,
   };
   XringMaliAbiGroupCreateReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_GROUP_CREATE,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS || rep.group_id == 0) {
      mesa_loge("pan_kmod_darwin: GROUP_CREATE failed kr=0x%x", kr);
      errno = EIO;
      return -1;
   }

   mach_vm_address_t fence_addr = 0;
   mach_vm_size_t fence_sz = 0;
   kr = g_iokit.IOConnectMapMemory64(ddev->conn, rep.fence_token,
                                     mach_task_self(), &fence_addr, &fence_sz,
                                     DARWIN_IOMAP_ANYWHERE | DARWIN_IOMAP_WRITE_COMBINE);
   if (kr != KERN_SUCCESS || !fence_addr) {
      XringMaliAbiGroupDestroy dreq = { .group_id = rep.group_id };
      (void)mali_call(ddev, XRING_MALI_METHOD_GROUP_DESTROY, &dreq, sizeof(dreq),
                      NULL, NULL);
      mesa_loge("pan_kmod_darwin: map fence page failed kr=0x%x token=0x%x",
                kr, rep.fence_token);
      errno = ENOMEM;
      return -1;
   }

   pthread_mutex_lock(&ddev->group_lock);
   int slot = -1;
   for (int i = 0; i < PAN_DARWIN_MAX_GROUPS; i++) {
      if (!ddev->groups[i].active) {
         slot = i;
         break;
      }
   }
   if (slot < 0) {
      pthread_mutex_unlock(&ddev->group_lock);
      g_iokit.IOConnectUnmapMemory64(ddev->conn, rep.fence_token,
                                     mach_task_self(), fence_addr);
      XringMaliAbiGroupDestroy dreq = { .group_id = rep.group_id };
      (void)mali_call(ddev, XRING_MALI_METHOD_GROUP_DESTROY, &dreq, sizeof(dreq),
                      NULL, NULL);
      errno = ENOSPC;
      return -1;
   }
   struct pan_darwin_group *g = &ddev->groups[slot];
   memset(g, 0, sizeof(*g));
   g->active = true;
   g->group_id = rep.group_id;
   g->subqueue_count = rep.subqueue_count;
   g->fence_token = rep.fence_token;
   g->fence_va = (volatile uint64_t *)(uintptr_t)fence_addr;
   g->fence_bytes = fence_sz;
   pthread_mutex_unlock(&ddev->group_lock);

   gc->group_handle = (uint32_t)rep.group_id;
   return 0;
}

static int
darwin_ioctl_group_destroy(struct pan_darwin_kmod_dev *ddev,
                           struct drm_panthor_group_destroy *gd)
{
   pthread_mutex_lock(&ddev->group_lock);
   struct pan_darwin_group *g = darwin_find_group_locked(ddev, gd->group_handle);
   uint32_t ftok = 0;
   mach_vm_address_t faddr = 0;
   if (g) {
      ftok = g->fence_token;
      faddr = (mach_vm_address_t)(uintptr_t)g->fence_va;
      g->fence_va = NULL;
      g->active = false;
   }
   pthread_mutex_unlock(&ddev->group_lock);

   if (faddr && ftok) {
      g_iokit.IOConnectUnmapMemory64(ddev->conn, ftok, mach_task_self(), faddr);
   }
   XringMaliAbiGroupDestroy req = { .group_id = gd->group_handle };
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_GROUP_DESTROY,
                                &req, sizeof(req), NULL, NULL);
   if (kr != KERN_SUCCESS) {
      errno = EIO;
      return -1;
   }
   return 0;
}

static int
darwin_ioctl_group_submit(struct pan_darwin_kmod_dev *ddev,
                          struct drm_panthor_group_submit *gs)
{
   const struct drm_panthor_queue_submit *qsubmits =
      (const struct drm_panthor_queue_submit *)(uintptr_t)gs->queue_submits.array;
   uint32_t count = gs->queue_submits.count;
   struct pan_darwin_sync_table *st = ddev->sync_table;

   /* Ensure all preceding WC CPU writes are visible to DRAM before GPU reads CS/descriptors */
   __asm__ volatile("dsb sy" ::: "memory");

   for (uint32_t i = 0; i < count; i++) {
      const struct drm_panthor_queue_submit *qs = &qsubmits[i];
      const struct drm_panthor_sync_op *syncs =
         (const struct drm_panthor_sync_op *)(uintptr_t)qs->syncs.array;
      uint32_t scount = qs->syncs.count;

      /* 1. Wait on any WAIT sync_ops before issuing this subqueue job */
      for (uint32_t s = 0; s < scount; s++) {
         if ((syncs[s].flags & DRM_PANTHOR_SYNC_OP_SIGNAL) != 0)
            continue;
         uint32_t h = syncs[s].handle;
         bool is_tl = ((syncs[s].flags & DRM_PANTHOR_SYNC_OP_HANDLE_TYPE_MASK) ==
                       DRM_PANTHOR_SYNC_OP_HANDLE_TYPE_TIMELINE_SYNCOBJ);
         uint64_t pt = is_tl ? syncs[s].timeline_value : 0;
         int wret = darwin_sync_wait_common(st, &h, is_tl ? &pt : NULL, 1,
                                            INT64_MAX,
                                            DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL |
                                            DRM_SYNCOBJ_WAIT_FLAGS_WAIT_FOR_SUBMIT,
                                            NULL);
         if (wret != 0)
            return wret;
      }

      /* 2. Submit real command stream if stream_size > 0; record last_fence per subqueue */
      uint64_t fence_seq = 0;
      if (qs->stream_size > 0) {
         XringMaliAbiGroupSubmit req = {
            .group_id = gs->group_handle,
            .stream_addr = qs->stream_addr,
            .stream_size = qs->stream_size,
            .subqueue_idx = qs->queue_index,
            .latest_flush = qs->latest_flush,
            .flags = 0,
         };
         XringMaliAbiGroupSubmitReply rep = {0};
         size_t rep_sz = sizeof(rep);
         kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_GROUP_SUBMIT,
                                      &req, sizeof(req), &rep, &rep_sz);
         if (kr != KERN_SUCCESS) {
            mesa_loge("pan_kmod_darwin: GROUP_SUBMIT failed kr=0x%x grp=%u q=%u sz=%u",
                      kr, gs->group_handle, qs->queue_index, qs->stream_size);
            errno = EIO;
            return -1;
         }
         fence_seq = rep.fence;
         pthread_mutex_lock(&ddev->group_lock);
         struct pan_darwin_group *g = darwin_find_group_locked(ddev, gs->group_handle);
         if (g && qs->queue_index < XRING_MALI_GROUP_MAX_SUBQUEUES)
            g->last_fence[qs->queue_index] = fence_seq;
         pthread_mutex_unlock(&ddev->group_lock);
      } else {
         /* Signal-only trailing qsubmit (e.g. panvk_queue_submit_init_signals): bind to last_fence */
         pthread_mutex_lock(&ddev->group_lock);
         struct pan_darwin_group *g = darwin_find_group_locked(ddev, gs->group_handle);
         if (g && qs->queue_index < XRING_MALI_GROUP_MAX_SUBQUEUES)
            fence_seq = g->last_fence[qs->queue_index];
         pthread_mutex_unlock(&ddev->group_lock);
      }

      /* 3. Attach fence to all SIGNAL sync_ops */
      struct pan_darwin_fence *f =
         fence_create_dep(gs->group_handle, qs->queue_index, fence_seq);
      bool signaled_any = false;
      pthread_mutex_lock(&st->lock);
      for (uint32_t s = 0; s < scount; s++) {
         if ((syncs[s].flags & DRM_PANTHOR_SYNC_OP_SIGNAL) == 0)
            continue;
         struct pan_darwin_syncobj *sobj = syncobj_get_locked(st, syncs[s].handle);
         if (!sobj)
            continue;
         bool is_tl = ((syncs[s].flags & DRM_PANTHOR_SYNC_OP_HANDLE_TYPE_MASK) ==
                       DRM_PANTHOR_SYNC_OP_HANDLE_TYPE_TIMELINE_SYNCOBJ);
         uint64_t pt = is_tl ? syncs[s].timeline_value : 0;
         syncobj_add_point_locked(sobj, pt, f);
         signaled_any = true;
      }
      if (signaled_any)
         pthread_cond_broadcast(&st->cond);
      pthread_mutex_unlock(&st->lock);
      fence_unref(f);
   }
   return 0;
}

static int
darwin_ioctl_group_get_state(struct pan_darwin_kmod_dev *ddev,
                             struct drm_panthor_group_get_state *st)
{
   XringMaliAbiGroupGetState req = { .group_id = st->group_handle };
   XringMaliAbiGroupGetStateReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_GROUP_GET_STATE,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS) {
      errno = EIO;
      return -1;
   }
   st->state = rep.state;
   st->fatal_queues = rep.fatal_queues;
   return 0;
}

static int
darwin_ioctl_tiler_heap_create(struct pan_darwin_kmod_dev *ddev,
                               struct drm_panthor_tiler_heap_create *thc)
{
   XringMaliAbiTilerHeapCreate req = {
      .chunk_size = thc->chunk_size,
      .initial_chunks = thc->initial_chunk_count,
      .max_chunks = thc->max_chunks,
      .target_in_flight = thc->target_in_flight,
   };
   XringMaliAbiTilerHeapCreateReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_TILER_HEAP_CREATE,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS || rep.handle == 0) {
      mesa_loge("pan_kmod_darwin: TILER_HEAP_CREATE failed kr=0x%x", kr);
      errno = ENOMEM;
      return -1;
   }
   thc->handle = (uint32_t)rep.handle;
   thc->tiler_heap_ctx_gpu_va = rep.tiler_heap_ctx_gpu_va;
   thc->first_heap_chunk_gpu_va = rep.first_heap_chunk_gpu_va;
   return 0;
}

static int
darwin_ioctl_tiler_heap_destroy(struct pan_darwin_kmod_dev *ddev,
                                struct drm_panthor_tiler_heap_destroy *thd)
{
   XringMaliAbiTilerHeapDestroy req = { .handle = thd->handle };
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_TILER_HEAP_DESTROY,
                                &req, sizeof(req), NULL, NULL);
   if (kr != KERN_SUCCESS) {
      errno = EIO;
      return -1;
   }
   return 0;
}

int
pan_darwin_ioctl(int fd, unsigned long request, void *arg)
{
   struct pan_darwin_kmod_dev *ddev = darwin_dev_from_fd(fd);
   if (!ddev) {
      errno = EBADF;
      return -1;
   }
   switch (request) {
   case DRM_IOCTL_PANTHOR_GROUP_CREATE:
      return darwin_ioctl_group_create(ddev, arg);
   case DRM_IOCTL_PANTHOR_GROUP_DESTROY:
      return darwin_ioctl_group_destroy(ddev, arg);
   case DRM_IOCTL_PANTHOR_GROUP_SUBMIT:
      return darwin_ioctl_group_submit(ddev, arg);
   case DRM_IOCTL_PANTHOR_GROUP_GET_STATE:
      return darwin_ioctl_group_get_state(ddev, arg);
   case DRM_IOCTL_PANTHOR_TILER_HEAP_CREATE:
      return darwin_ioctl_tiler_heap_create(ddev, arg);
   case DRM_IOCTL_PANTHOR_TILER_HEAP_DESTROY:
      return darwin_ioctl_tiler_heap_destroy(ddev, arg);
   default:
      mesa_loge("pan_kmod_darwin: unsupported ioctl 0x%lx", request);
      errno = ENOTSUP;
      return -1;
   }
}

/* ---------------- Panthor helper exports (replace panthor_kmod.c on Darwin) ---------------- */

uint32_t
panthor_kmod_get_flush_id(const struct pan_kmod_dev *dev)
{
   const struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   XringMaliAbiTimestampReply rep = {0};
   size_t rep_sz = sizeof(rep);
   if (mali_call(ddev, XRING_MALI_METHOD_GET_TIMESTAMP, NULL, 0, &rep, &rep_sz) ==
       KERN_SUCCESS) {
      return rep.latest_flush ? rep.latest_flush : 1u;
   }
   return 1u;
}

const struct drm_panthor_csif_info *
panthor_kmod_get_csif_props(const struct pan_kmod_dev *dev)
{
   const struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   return &ddev->csif_info;
}

/* ---------------- pan_kmod_ops implementation ---------------- */

static struct pan_kmod_dev *
pan_darwin_dev_create(int fd, uint32_t flags,
                      const struct pan_kmod_allocator *allocator)
{
   (void)fd;
   if (!darwin_iokit_ready())
      return NULL;

   const char *override = getenv("PAN_DARWIN_SERVICE");
   const char *candidates[3] = {
      override && override[0] ? override : NULL,
      XRING_MALI_ACCEL_SERVICE_NAME,
      XRING_MALI_SERVICE_NAME,
   };

   darwin_io_connect_t conn = 0;
   for (int i = 0; i < 3 && !conn; i++) {
      if (!candidates[i])
         continue;
      darwin_cf_dict_t match = g_iokit.IOServiceMatching(candidates[i]);
      if (!match)
         continue;
      darwin_io_service_t svc = g_iokit.IOServiceGetMatchingService(0, match);
      if (!svc)
         continue;
      kern_return_t kr = g_iokit.IOServiceOpen(svc, mach_task_self(),
                                               XRING_MALI_PLUGIN_OPEN_TYPE, &conn);
      g_iokit.IOObjectRelease(svc);
      if (kr != KERN_SUCCESS)
         conn = 0;
   }
   if (!conn) {
      mesa_loge("pan_kmod_darwin: failed to open IOAcceleratorES / XringMaliCsf");
      return NULL;
   }

   struct pan_darwin_kmod_dev *ddev = pan_kmod_alloc(allocator, sizeof(*ddev));
   if (!ddev) {
      g_iokit.IOServiceClose(conn);
      return NULL;
   }
   ddev->conn = conn;
   pthread_mutex_init(&ddev->group_lock, NULL);

   /* Probe sandbox-admitted selector 0..255 with 'NTNL' {magic, 0xFFFFFFFF} header */
   const uint32_t probe[2] = { XRING_MALI_TUNNEL_MAGIC, XRING_MALI_TUNNEL_PROBE };
   for (uint32_t s = 0; s < 256u; s++) {
      size_t out_sz = 0;
      if (g_iokit.IOConnectCallStructMethod(conn, s, probe, sizeof(probe), NULL,
                                            &out_sz) == KERN_SUCCESS) {
         ddev->use_tunnel = true;
         ddev->tunnel_selector = s;
         break;
      }
   }

   /* Query v2 device info */
   size_t info_sz = sizeof(ddev->abi_info);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_QUERY_DEVICE_INFO,
                                NULL, 0, &ddev->abi_info, &info_sz);
   if (kr != KERN_SUCCESS || info_sz != sizeof(ddev->abi_info) ||
       ddev->abi_info.abi_version != XRING_MALI_ABI_VERSION) {
      mesa_loge("pan_kmod_darwin: QUERY_DEVICE_INFO failed kr=0x%x sz=%zu ver=%u",
                kr, info_sz, ddev->abi_info.abi_version);
      goto err_close;
   }

   ddev->sync_table = sync_table_create(ddev);
   if (!ddev->sync_table)
      goto err_close;

   struct util_sync_provider *sync_ops =
      darwin_sync_provider_from_table(ddev->sync_table);
   if (!sync_ops) {
      sync_table_unref(ddev->sync_table);
      goto err_close;
   }
   /* Table ref is now shared by ddev->sync_table and sync_ops */
   p_atomic_inc(&ddev->sync_table->refcnt);

   int syn_fd = darwin_dev_register(ddev);
   if (syn_fd < 0) {
      sync_ops->finalize(sync_ops);
      sync_table_unref(ddev->sync_table);
      goto err_close;
   }

   struct pan_kmod_driver drv_info = {
      .version = { .major = 1, .minor = 7 },
   };
   /* Strip OWNS_FD so pan_kmod_dev_cleanup() never calls POSIX close() on syn_fd */
   uint32_t kflags = flags & ~PAN_KMOD_DEV_FLAG_OWNS_FD;
   if (pan_kmod_dev_init(&ddev->base, syn_fd, kflags, &drv_info, allocator,
                         &pan_darwin_kmod_ops, sync_ops) != 0) {
      darwin_dev_unregister(syn_fd);
      sync_ops->finalize(sync_ops);
      sync_table_unref(ddev->sync_table);
      goto err_close;
   }

   const XringMaliAbiDeviceInfo *info = &ddev->abi_info;
   ddev->csif_info = (struct drm_panthor_csif_info){
      .csg_slot_count = info->group_num ? info->group_num : 8u,
      .cs_slot_count = info->stream_num ? info->stream_num : 4u,
      .cs_reg_count = info->cs_reg_count ? info->cs_reg_count
                                         : (((info->gpu_id >> 28) >= 12u) ? 128u : 96u),
      .scoreboard_slot_count =
         info->scoreboard_slot_count ? info->scoreboard_slot_count : 8u,
      .unpreserved_cs_reg_count =
         info->unpreserved_cs_reg_count ? info->unpreserved_cs_reg_count : 4u,
   };

   struct pan_kmod_dev_props *props = &ddev->base.props;
   *props = (struct pan_kmod_dev_props){
      .gpu_id = info->gpu_id,
      .gpu_variant = info->core_features & 0xffu,
      .gpu_features = info->gpu_features,
      .shader_present = info->shader_present,
      .tiler_features = info->tiler_features,
      .mem_features = info->mem_features,
      .mmu_features = info->mmu_features,
      .pgsize_bitmap = PAN_PGSIZE_4K,
      .l2_features = info->l2_features,
      .afbc_features = 0,
      .max_threads_per_wg =
         info->thread_max_workgroup_size ? info->thread_max_workgroup_size : 1024u,
      .max_threads_per_core =
         info->thread_max_threads ? info->thread_max_threads : 2048u,
      .max_tasks_per_core =
         (info->thread_features >> 24) ? (uint8_t)(info->thread_features >> 24) : 16u,
      .num_registers_per_core =
         (info->thread_features & 0x3fffffu) ? (info->thread_features & 0x3fffffu) : 65536u,
      .max_tls_instance_per_core =
         info->thread_max_threads ? info->thread_max_threads : 2048u,
      .gpu_can_query_timestamp = info->timestamp_frequency != 0,
      .timestamp_device_coherent = true,
      .timestamp_frequency = info->timestamp_frequency,
      .timestamp_cycles_to_ns_factor =
         info->timestamp_frequency
            ? (double)1000000000.0 / (double)info->timestamp_frequency
            : 0.0,
      .allowed_group_priorities_mask =
         PAN_KMOD_GROUP_ALLOW_PRIORITY_LOW |
         PAN_KMOD_GROUP_ALLOW_PRIORITY_MEDIUM |
         PAN_KMOD_GROUP_ALLOW_PRIORITY_HIGH |
         PAN_KMOD_GROUP_ALLOW_PRIORITY_REALTIME,
      /* WC driver-allocated BOs are host-coherent without WB_MMAP cache maintenance */
      .supported_bo_flags = PAN_KMOD_BO_FLAG_EXECUTABLE |
                            PAN_KMOD_BO_FLAG_NO_MMAP |
                            PAN_KMOD_BO_FLAG_GPU_UNCACHED,
      .supported_vm_op_flags = 0,
      .is_io_coherent = (info->flags & XRING_MALI_DEV_FLAG_NON_COHERENT) == 0,
   };
   memcpy(props->texture_features, info->texture_features,
          sizeof(props->texture_features));

   return &ddev->base;

err_close:
   pthread_mutex_destroy(&ddev->group_lock);
   g_iokit.IOServiceClose(conn);
   pan_kmod_free(allocator, ddev);
   return NULL;
}

static void
pan_darwin_dev_destroy(struct pan_kmod_dev *dev)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);

   /* Clean up any remaining mapped group fence pages */
   pthread_mutex_lock(&ddev->group_lock);
   for (int i = 0; i < PAN_DARWIN_MAX_GROUPS; i++) {
      if (ddev->groups[i].active && ddev->groups[i].fence_va) {
         g_iokit.IOConnectUnmapMemory64(ddev->conn, ddev->groups[i].fence_token,
                                        mach_task_self(),
                                        (mach_vm_address_t)(uintptr_t)ddev->groups[i].fence_va);
         ddev->groups[i].fence_va = NULL;
         ddev->groups[i].active = false;
      }
   }
   pthread_mutex_unlock(&ddev->group_lock);

   darwin_dev_unregister(dev->fd);
   pan_kmod_dev_cleanup(dev);
   sync_table_unref(ddev->sync_table);
   pthread_mutex_destroy(&ddev->group_lock);
   g_iokit.IOServiceClose(ddev->conn);
   pan_kmod_free(dev->allocator, ddev);
}

static struct pan_kmod_va_range
pan_darwin_dev_query_user_va_range(const struct pan_kmod_dev *dev)
{
   const struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   uint64_t start = ddev->abi_info.va_start ? ddev->abi_info.va_start : XRING_MALI_USER_VA_MIN;
   uint64_t size = ddev->abi_info.va_size ? ddev->abi_info.va_size
                                          : (XRING_MALI_USER_VA_MAX - start);
   return (struct pan_kmod_va_range){ .start = start, .size = size };
}

static struct pan_kmod_bo *
pan_darwin_bo_alloc(struct pan_kmod_dev *dev, struct pan_kmod_vm *exclusive_vm,
                    uint64_t size, uint32_t flags)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   uint64_t aligned = (size + 4095ULL) & ~4095ULL;
   if (aligned == 0)
      aligned = 4096ULL;

   struct pan_darwin_kmod_bo *dbo = pan_kmod_dev_alloc(dev, sizeof(*dbo));
   if (!dbo)
      return NULL;

   uint32_t kflags = XRING_MALI_BO_FLAG_WRITE_COMBINE;
   if (flags & PAN_KMOD_BO_FLAG_EXECUTABLE)
      kflags |= XRING_MALI_BO_FLAG_EXEC;

   XringMaliAbiBoAlloc req = {
      .bytes = aligned,
      .flags = kflags,
      .align_log2 = 12u,
   };
   XringMaliAbiBoAllocReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_BO_ALLOC,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS || rep.handle == 0) {
      pan_kmod_dev_free(dev, dbo);
      return NULL;
   }

   simple_mtx_init(&dbo->map_lock, mtx_plain);
   dbo->kmd_handle = rep.handle;
   pan_kmod_bo_init(&dbo->base, dev, exclusive_vm, rep.bytes, flags,
                    (uint32_t)rep.handle);
   return &dbo->base;
}

struct pan_kmod_bo *
pan_darwin_bo_import_host(struct pan_kmod_dev *dev, void *host_ptr,
                          uint64_t size)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   if (!host_ptr || (((uintptr_t)host_ptr | size) & 4095ULL) || size == 0)
      return NULL;

   struct pan_darwin_kmod_bo *dbo = pan_kmod_dev_alloc(dev, sizeof(*dbo));
   if (!dbo)
      return NULL;

   XringMaliAbiBoImport req = {
      .user_va = (uint64_t)(uintptr_t)host_ptr,
      .bytes = size,
      .flags = XRING_MALI_BO_FLAG_HOST_IMPORTED,
   };
   XringMaliAbiBoAllocReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_BO_IMPORT,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS || rep.handle == 0) {
      mesa_loge("pan_kmod_darwin: BO_IMPORT failed kr=0x%x va=%p sz=%" PRIu64,
                kr, host_ptr, size);
      pan_kmod_dev_free(dev, dbo);
      return NULL;
   }

   simple_mtx_init(&dbo->map_lock, mtx_plain);
   dbo->kmd_handle = rep.handle;
   dbo->is_host_import = true;
   dbo->cpu_addr = host_ptr;
   dbo->cpu_size = rep.bytes;
   pan_kmod_bo_init(&dbo->base, dev, NULL, rep.bytes, PAN_KMOD_BO_FLAG_IMPORTED,
                    (uint32_t)rep.handle);

   simple_mtx_lock(&dev->handle_to_bo.lock);
   struct pan_kmod_bo **slot =
      util_sparse_array_get(&dev->handle_to_bo.array, dbo->base.handle);
   if (!slot) {
      simple_mtx_unlock(&dev->handle_to_bo.lock);
      XringMaliAbiBoFree freq = { .handle = dbo->kmd_handle };
      (void)mali_call(ddev, XRING_MALI_METHOD_BO_FREE, &freq, sizeof(freq), NULL, NULL);
      simple_mtx_destroy(&dbo->map_lock);
      pan_kmod_dev_free(dev, dbo);
      return NULL;
   }
   *slot = &dbo->base;
   simple_mtx_unlock(&dev->handle_to_bo.lock);
   p_atomic_inc(&ddev->host_import_count);

   return &dbo->base;
}

static void
pan_darwin_bo_unmap_locked(struct pan_darwin_kmod_dev *ddev,
                           struct pan_darwin_kmod_bo *dbo)
{
   if (dbo->is_host_import || !dbo->cpu_addr)
      return;
   g_iokit.IOConnectUnmapMemory64(ddev->conn, dbo->map_token, mach_task_self(),
                                  (mach_vm_address_t)(uintptr_t)dbo->cpu_addr);
   XringMaliAbiBoCpuUnmap ureq = {
      .handle = dbo->kmd_handle,
      .token = dbo->map_token,
   };
   (void)mali_call(ddev, XRING_MALI_METHOD_BO_CPU_UNMAP, &ureq, sizeof(ureq),
                   NULL, NULL);
   dbo->cpu_addr = NULL;
   dbo->cpu_size = 0;
   dbo->map_token = 0;
   dbo->map_refcnt = 0;
}

static void
pan_darwin_bo_free(struct pan_kmod_bo *bo)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(bo->dev, struct pan_darwin_kmod_dev, base);
   struct pan_darwin_kmod_bo *dbo =
      container_of(bo, struct pan_darwin_kmod_bo, base);

   pan_kmod_bo_cleanup(bo);

   simple_mtx_lock(&dbo->map_lock);
   pan_darwin_bo_unmap_locked(ddev, dbo);
   simple_mtx_unlock(&dbo->map_lock);
   simple_mtx_destroy(&dbo->map_lock);

   if (dbo->is_host_import)
      p_atomic_dec(&ddev->host_import_count);
   XringMaliAbiBoFree req = { .handle = dbo->kmd_handle };
   (void)mali_call(ddev, XRING_MALI_METHOD_BO_FREE, &req, sizeof(req), NULL, NULL);
   pan_kmod_dev_free(bo->dev, dbo);
}

static struct pan_kmod_bo *
pan_darwin_bo_import(struct pan_kmod_dev *dev, int fd)
{
   (void)dev; (void)fd;
   errno = ENOTSUP;
   return NULL;
}

static int
pan_darwin_bo_export(struct pan_kmod_bo *bo)
{
   (void)bo;
   errno = ENOTSUP;
   return -1;
}

static void *
pan_darwin_bo_mmap(struct pan_kmod_bo *bo, int prot, int flags, void *host_addr)
{
   (void)prot; (void)flags; (void)host_addr;
   struct pan_darwin_kmod_dev *ddev =
      container_of(bo->dev, struct pan_darwin_kmod_dev, base);
   struct pan_darwin_kmod_bo *dbo =
      container_of(bo, struct pan_darwin_kmod_bo, base);

   if (dbo->is_host_import)
      return dbo->cpu_addr;

   simple_mtx_lock(&dbo->map_lock);
   if (dbo->cpu_addr) {
      dbo->map_refcnt++;
      void *addr = dbo->cpu_addr;
      simple_mtx_unlock(&dbo->map_lock);
      return addr;
   }

   XringMaliAbiBoCpuMap req = { .handle = dbo->kmd_handle };
   XringMaliAbiBoCpuMapReply rep = {0};
   size_t rep_sz = sizeof(rep);
   kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_BO_CPU_MAP,
                                &req, sizeof(req), &rep, &rep_sz);
   if (kr != KERN_SUCCESS || rep.token == 0) {
      simple_mtx_unlock(&dbo->map_lock);
      errno = ENOMEM;
      return MAP_FAILED;
   }

   mach_vm_address_t addr = 0;
   mach_vm_size_t sz = 0;
   kr = g_iokit.IOConnectMapMemory64(ddev->conn, rep.token, mach_task_self(),
                                     &addr, &sz,
                                     DARWIN_IOMAP_ANYWHERE | DARWIN_IOMAP_WRITE_COMBINE);
   if (kr != KERN_SUCCESS || !addr) {
      XringMaliAbiBoCpuUnmap ureq = {
         .handle = dbo->kmd_handle,
         .token = rep.token,
      };
      (void)mali_call(ddev, XRING_MALI_METHOD_BO_CPU_UNMAP, &ureq, sizeof(ureq),
                      NULL, NULL);
      simple_mtx_unlock(&dbo->map_lock);
      errno = ENOMEM;
      return MAP_FAILED;
   }

   dbo->map_token = rep.token;
   dbo->cpu_addr = (void *)(uintptr_t)addr;
   dbo->cpu_size = sz;
   dbo->map_refcnt = 1;
   simple_mtx_unlock(&dbo->map_lock);
   return dbo->cpu_addr;
}

static int
pan_darwin_bo_munmap(struct pan_kmod_bo *bo, void *addr)
{
   (void)addr;
   struct pan_darwin_kmod_dev *ddev =
      container_of(bo->dev, struct pan_darwin_kmod_dev, base);
   struct pan_darwin_kmod_bo *dbo =
      container_of(bo, struct pan_darwin_kmod_bo, base);

   if (dbo->is_host_import)
      return 0;

   simple_mtx_lock(&dbo->map_lock);
   if (dbo->map_refcnt > 0) {
      dbo->map_refcnt--;
      if (dbo->map_refcnt == 0)
         pan_darwin_bo_unmap_locked(ddev, dbo);
   }
   simple_mtx_unlock(&dbo->map_lock);
   return 0;
}

static int
pan_darwin_flush_bo_map_syncs(struct pan_kmod_dev *dev)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);

   __asm__ volatile("dsb sy" ::: "memory");

   util_dynarray_foreach(&dev->pending_bo_syncs.array,
                         struct pan_kmod_deferred_bo_sync, sync) {
      struct pan_darwin_kmod_bo *dbo =
         container_of(sync->bo, struct pan_darwin_kmod_bo, base);
      if (!dbo->is_host_import)
         continue;
      XringMaliAbiBoCpuSync req = {
         .handle = dbo->kmd_handle,
         .offset = sync->start,
         .size = sync->size,
         .direction = (sync->type == PAN_KMOD_BO_SYNC_CPU_CACHE_FLUSH)
                         ? XRING_MALI_SYNC_TO_DEVICE
                         : XRING_MALI_SYNC_FROM_DEVICE,
      };
      (void)mali_call(ddev, XRING_MALI_METHOD_BO_CPU_SYNC, &req, sizeof(req),
                      NULL, NULL);
   }
   return 0;
}

static bool
pan_darwin_bo_wait(struct pan_kmod_bo *bo, int64_t timeout_ns,
                   bool for_read_only_access)
{
   (void)bo; (void)timeout_ns; (void)for_read_only_access;
   return true;
}

static struct pan_kmod_vm *
pan_darwin_vm_create(struct pan_kmod_dev *dev, uint32_t flags,
                     uint64_t va_start, uint64_t va_range)
{
   (void)va_start; (void)va_range;
   struct pan_darwin_kmod_vm *vm = pan_kmod_dev_alloc(dev, sizeof(*vm));
   if (!vm)
      return NULL;
   pan_kmod_vm_init(&vm->base, dev, 1u, flags);
   return &vm->base;
}

static void
pan_darwin_vm_destroy(struct pan_kmod_vm *vm)
{
   struct pan_darwin_kmod_vm *dvm =
      container_of(vm, struct pan_darwin_kmod_vm, base);
   pan_kmod_vm_cleanup(vm);
   pan_kmod_dev_free(vm->dev, dvm);
}

static int
pan_darwin_vm_bind(struct pan_kmod_vm *vm, enum pan_kmod_vm_op_mode mode,
                   struct pan_kmod_vm_op *ops, uint32_t op_count)
{
   struct pan_darwin_kmod_dev *ddev =
      container_of(vm->dev, struct pan_darwin_kmod_dev, base);
   struct pan_darwin_sync_table *st = ddev->sync_table;

   for (uint32_t i = 0; i < op_count; i++) {
      struct pan_kmod_vm_op *op = &ops[i];
      if (pan_kmod_vm_op_check(vm, mode, op))
         return -1;

      if (mode == PAN_KMOD_VM_OP_MODE_ASYNC && op->wait.count > 0) {
         for (uint32_t w = 0; w < op->wait.count; w++) {
            uint32_t h = op->wait.array[w].handle;
            uint64_t pt = op->wait.array[w].point;
            if (darwin_sync_wait_common(st, &h, pt ? &pt : NULL, 1, INT64_MAX,
                                        DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL |
                                        DRM_SYNCOBJ_WAIT_FLAGS_WAIT_FOR_SUBMIT,
                                        NULL) != 0)
               return -1;
         }
      }

      if (op->type == PAN_KMOD_VM_OP_TYPE_MAP) {
         struct pan_darwin_kmod_bo *dbo =
            container_of(op->map.bo, struct pan_darwin_kmod_bo, base);
         uint32_t vflags = XRING_MALI_VM_FLAG_READ | XRING_MALI_VM_FLAG_WRITE;
         if (op->map.bo->flags & PAN_KMOD_BO_FLAG_EXECUTABLE)
            vflags |= XRING_MALI_VM_FLAG_EXEC;
         if (op->map.bo->flags & PAN_KMOD_BO_FLAG_GPU_UNCACHED)
            vflags |= XRING_MALI_VM_FLAG_NON_CACHEABLE;

         XringMaliAbiVmMap req = {
            .handle = dbo->kmd_handle,
            .gpu_va = op->va.start,
            .size = op->va.size,
            .bo_offset = (uint64_t)op->map.bo_offset,
            .flags = vflags,
         };
         XringMaliAbiVmMapReply rep = {0};
         size_t rep_sz = sizeof(rep);
         kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_VM_MAP,
                                      &req, sizeof(req), &rep, &rep_sz);
         if (kr != KERN_SUCCESS) {
            mesa_loge("pan_kmod_darwin: VM_MAP failed kr=0x%x va=0x%" PRIx64 " sz=0x%" PRIx64,
                      kr, op->va.start, op->va.size);
            return -1;
         }
         op->va.start = rep.gpu_va;
      } else if (op->type == PAN_KMOD_VM_OP_TYPE_UNMAP) {
         XringMaliAbiVmUnmap req = {
            .gpu_va = op->va.start,
            .size = op->va.size,
         };
         kern_return_t kr = mali_call(ddev, XRING_MALI_METHOD_VM_UNMAP,
                                      &req, sizeof(req), NULL, NULL);
         if (kr != KERN_SUCCESS) {
            mesa_loge("pan_kmod_darwin: VM_UNMAP failed kr=0x%x va=0x%" PRIx64,
                      kr, op->va.start);
            return -1;
         }
      }

      if (mode == PAN_KMOD_VM_OP_MODE_ASYNC && op->signal.count > 0) {
         pthread_mutex_lock(&st->lock);
         for (uint32_t s = 0; s < op->signal.count; s++) {
            struct pan_darwin_syncobj *sobj =
               syncobj_get_locked(st, op->signal.array[s].handle);
            if (sobj)
               syncobj_add_point_locked(sobj, op->signal.array[s].point, NULL);
         }
         pthread_cond_broadcast(&st->cond);
         pthread_mutex_unlock(&st->lock);
      }
   }
   return 0;
}

static enum pan_kmod_vm_state
pan_darwin_vm_query_state(struct pan_kmod_vm *vm)
{
   (void)vm;
   return PAN_KMOD_VM_USABLE;
}

static uint64_t
pan_darwin_query_timestamp(const struct pan_kmod_dev *dev)
{
   const struct pan_darwin_kmod_dev *ddev =
      container_of(dev, struct pan_darwin_kmod_dev, base);
   XringMaliAbiTimestampReply rep = {0};
   size_t rep_sz = sizeof(rep);
   if (mali_call(ddev, XRING_MALI_METHOD_GET_TIMESTAMP, NULL, 0, &rep, &rep_sz) ==
       KERN_SUCCESS) {
      return rep.timestamp;
   }
   return 0;
}

static void
pan_darwin_bo_label(struct pan_kmod_dev *dev, struct pan_kmod_bo *bo,
                    const char *label)
{
   (void)dev; (void)bo; (void)label;
}

const struct pan_kmod_ops pan_darwin_kmod_ops = {
   .dev_create = pan_darwin_dev_create,
   .dev_destroy = pan_darwin_dev_destroy,
   .dev_query_user_va_range = pan_darwin_dev_query_user_va_range,
   .bo_alloc = pan_darwin_bo_alloc,
   .bo_free = pan_darwin_bo_free,
   .bo_import = pan_darwin_bo_import,
   .bo_export = pan_darwin_bo_export,
   .bo_mmap = pan_darwin_bo_mmap,
   .bo_munmap = pan_darwin_bo_munmap,
   .bo_wait = pan_darwin_bo_wait,
   .flush_bo_map_syncs = pan_darwin_flush_bo_map_syncs,
   .vm_create = pan_darwin_vm_create,
   .vm_destroy = pan_darwin_vm_destroy,
   .vm_bind = pan_darwin_vm_bind,
   .vm_query_state = pan_darwin_vm_query_state,
   .query_timestamp = pan_darwin_query_timestamp,
   .bo_set_label = pan_darwin_bo_label,
};
