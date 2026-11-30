"""Compile the actual Darwin sync-query routines against a mock completed-fence page."""

import argparse
from pathlib import Path
import subprocess
import tempfile


parser = argparse.ArgumentParser()
parser.add_argument("source", type=Path)
parser.add_argument("scenario", choices=["batch", "prefix", "idle", "failure", "retired", "submitted",
                                         "cached", "late_completion", "wait_again", "wait_error",
                                         "query_then_wait", "query_then_wait_pending"])
args = parser.parse_args()
source = args.source.read_text()


def section(first, last):
    begin = source.index(first)
    return source[begin:source.index(last, begin)]


program = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <stdio.h>
#define PAN_DARWIN_MAX_FENCE_DEPS 8
#define XRING_MALI_FENCE_SLOT_QWORDS 1
#define XRING_MALI_METHOD_GROUP_WAIT 17
#define DRM_SYNCOBJ_QUERY_FLAGS_LAST_SUBMITTED 1
#define DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL 1
#define DRM_SYNCOBJ_WAIT_FLAGS_WAIT_FOR_SUBMIT 2
#define DRM_SYNCOBJ_WAIT_FLAGS_WAIT_AVAILABLE 4
#define KERN_SUCCESS 0
#define kIOReturnTimeout 6
#define KERN_OPERATION_TIMED_OUT 49
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define p_atomic_read(x) (*(x))
#define p_atomic_set(x,v) (*(x) = (v))
#define p_atomic_cmpxchg(x,old,v) ((*(x) == (old)) ? (*(x) = (v), (old)) : *(x))
#define p_atomic_inc(x) ++(*(x))
typedef int kern_return_t;
typedef struct { uint64_t group_id, fence, timeout_ns; uint32_t subqueue_idx; } XringMaliAbiGroupWait;
typedef struct { uint64_t completed_fence; } XringMaliAbiGroupWaitReply;
struct pan_darwin_group { uint64_t group_id; uint64_t *fence_va; uint32_t subqueue_count; };
struct pan_darwin_kmod_dev {
   pthread_mutex_t group_lock;
   int32_t host_import_count;
   struct pan_darwin_group groups[2];
};
""" + section("struct pan_darwin_fence_dep {", "struct pan_darwin_group {") + r"""
struct pan_darwin_sync_table {
   pthread_mutex_t lock;
   pthread_cond_t cond;
   struct pan_darwin_kmod_dev *dev;
   struct pan_darwin_syncobj *obj;
};
struct util_sync_provider { struct pan_darwin_sync_table *table; };

static unsigned flush_calls, unrefs, blocking_waits;
static int flush_result, blocking_result;
static uint64_t flush_group;
static uint64_t *advance_on_flush;
static kern_return_t
mali_call(struct pan_darwin_kmod_dev *dev, unsigned method, const void *req, size_t len,
          void *reply, size_t *reply_len)
{
   assert(method == XRING_MALI_METHOD_GROUP_WAIT);
   assert(len == sizeof(XringMaliAbiGroupWait) && *reply_len == sizeof(XringMaliAbiGroupWaitReply));
   const XringMaliAbiGroupWait *wait = req;
   if (wait->fence) {
      assert(wait->group_id == 42 && wait->timeout_ns != 0);
      ++blocking_waits;
      if (blocking_result)
         return blocking_result;
      dev->groups[1].fence_va[0] = wait->fence;
      ((XringMaliAbiGroupWaitReply *)reply)->completed_fence = wait->fence;
      return KERN_SUCCESS;
   }
   assert(wait->fence == 0 && wait->timeout_ns == 0);
   flush_calls++;
   flush_group = wait->group_id;
   if (advance_on_flush)
      *advance_on_flush = 5;
   return flush_result;
}

static struct pan_darwin_group *
darwin_find_group_locked(struct pan_darwin_kmod_dev *dev, uint64_t group)
{
   for (size_t i = 0; i < 2; i++) {
      if (dev->groups[i].group_id == group)
         return &dev->groups[i];
   }
   return NULL;
}

static void
fence_unref(struct pan_darwin_fence *f)
{
   if (f)
      unrefs++;
}

static struct pan_darwin_syncobj *
syncobj_get_locked(struct pan_darwin_sync_table *table, uint32_t handle)
{
   return handle == 1 ? table->obj : NULL;
}

static struct pan_darwin_sync_table *
sync_prov_table(struct util_sync_provider *p)
{
   return p->table;
}

static int64_t os_time_get_nano(void) { return 1000; }
static void darwin_cond_timedwait_mono(pthread_cond_t *cond, pthread_mutex_t *lock, int64_t timeout)
{
   assert(0 && "This fixture has no missing timeline submit");
}
""" + section("static struct pan_darwin_fence *\nfence_ref", "static void\nfence_unref") + section(
    "static void\nfence_add_dep", "static struct pan_darwin_group *\ndarwin_find_group_locked") + section(
              "static " + ("kern_return_t\ndarwin_flush_host_imports" if
                             "darwin_flush_host_imports(" in source else
                             "void\ndarwin_sync_host_imports_once"),
              "/* ---------------- Syncobj table") + section(
    "/* Query the completed prefix" if "syncobj_query_completed_locked(" in source
    else "/* Prune old signaled timeline points", "/* Find fence covering") + section(
    "static bool\nsyncobj_find_fence_locked", "static void\ndarwin_cond_timedwait_mono") + section(
    "static int\ndarwin_sync_wait_common", "static int\ndarwin_sync_wait(") + section(
    "static int\ndarwin_sync_query", "static int\ndarwin_sync_transfer") + r"""
int main(int argc, char **argv)
{
   assert(argc == 2);
   const char *scenario = argv[1];
   uint64_t completion = 5;
   uint64_t other_completion = 5;
   struct pan_darwin_kmod_dev dev = {
      .group_lock = PTHREAD_MUTEX_INITIALIZER,
      .host_import_count = 1,
      .groups = {{.group_id=41,.fence_va=&completion,.subqueue_count=1},
                 {.group_id=42,.fence_va=&other_completion,.subqueue_count=1}},
   };
   struct pan_darwin_fence fences[5] = {0};
   struct pan_darwin_sync_point entries[5] = {0};
   for (uint32_t i=0; i<5; i++) {
      fences[i].dep_count = 1;
      fences[i].deps[0] = (struct pan_darwin_fence_dep){.group_id=41+i%2,.seq=i+1};
      entries[i] = (struct pan_darwin_sync_point){.point=100+i,.fence=&fences[i]};
   }
   struct pan_darwin_syncobj obj = {.points=entries,.point_count=5};
   struct pan_darwin_sync_table table = {.lock=PTHREAD_MUTEX_INITIALIZER,.dev=&dev,.obj=&obj};
   struct util_sync_provider provider = {.table=&table};
   uint32_t handle = 1;
   unsigned flags = 0;
   uint64_t value = UINT64_MAX;
   if (!strcmp(scenario,"wait_again") || !strcmp(scenario,"wait_error")) {
      completion = 1;
      other_completion = 0;
      if (!strcmp(scenario,"wait_error"))
         blocking_result = kIOReturnTimeout;
      uint64_t point = 101;
      uint32_t first = UINT32_MAX;
      int rc = darwin_sync_wait_common(&table, &handle, &point, 1, 100000,
                                      DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL, &first);
      printf("%s rc=%d physical_waits=%u extra_flushes=%u\n", scenario, rc, blocking_waits, flush_calls);
      fflush(stdout);
      assert(blocking_waits == 1 && flush_calls == 0);
      if (blocking_result)
         assert(rc == -1 && errno == ETIME && first == UINT32_MAX);
      else
         assert(rc == 0 && first == 0);
      return 0;
   }
   if (!strcmp(scenario,"prefix") || !strcmp(scenario,"late_completion"))
      completion = 3;
   if (!strcmp(scenario,"late_completion"))
      advance_on_flush = &completion;
   bool query_then_wait = !strcmp(scenario, "query_then_wait");
   bool query_then_wait_pending = !strcmp(scenario, "query_then_wait_pending");
   if (!strcmp(scenario,"cached") || query_then_wait || query_then_wait_pending)
      obj.point_count = 4;
   if (query_then_wait_pending)
      other_completion = 2;
   if (!strcmp(scenario,"failure"))
      flush_result = 7;
   if (!strcmp(scenario,"idle"))
      dev.host_import_count = 0;
   if (!strcmp(scenario,"retired"))
      dev.groups[0].group_id = 0;
   if (!strcmp(scenario,"submitted"))
      flags = DRM_SYNCOBJ_QUERY_FLAGS_LAST_SUBMITTED;
   int rc = darwin_sync_query(&provider,&handle,&value,1,flags);
   printf("%s rc=%d point=%llu flushes=%u group=%llu retired=%u remaining=%u\n",
          scenario,rc,(unsigned long long)value,flush_calls,(unsigned long long)flush_group,
          unrefs,obj.point_count);
   fflush(stdout);
   if (!strcmp(scenario,"failure")) {
      assert(rc == -1 && errno == EIO && flush_calls == 1 && !unrefs && obj.point_count == 5);
      for (unsigned i=0;i<5;i++)
         assert(!fences[i].host_synced);
      return 0;
   }
   assert(rc == 0);
   if (query_then_wait || query_then_wait_pending) {
      assert(value == (query_then_wait_pending ? 102 : 103));
      assert(flush_calls == 1 && obj.point_count == 4);
      uint64_t point = 103;
      uint32_t first = UINT32_MAX;
      int wait_rc = darwin_sync_wait_common(&table, &handle, &point, 1, 100000,
                                           DRM_SYNCOBJ_WAIT_FLAGS_WAIT_ALL, &first);
      printf("%s wait_rc=%d physical_waits=%u query_and_wait_flushes=%u\n",
             scenario, wait_rc, blocking_waits, flush_calls);
      fflush(stdout);
      assert(wait_rc == 0 && first == 0 && flush_calls == 1);
      assert(blocking_waits == (query_then_wait_pending ? 1 : 0));
   } else if (!strcmp(scenario,"prefix") || !strcmp(scenario,"late_completion")) {
      assert(flush_calls == 1 && value == 103 && unrefs == 4 && obj.point_count == 2);
      assert(obj.points[1].fence == &fences[4] && !fences[4].host_synced);
      if (advance_on_flush) {
         assert(darwin_sync_query(&provider, &handle, &value, 1, flags) == 0);
         assert(flush_calls == 2 && value == 104 && fences[4].host_synced);
      }
   } else if (!strcmp(scenario,"cached")) {
      assert(flush_calls == 1 && value == 103 && obj.point_count == 4);
      assert(darwin_sync_query(&provider, &handle, &value, 1, flags) == 0);
      assert(flush_calls == 1 && value == 103);
   } else if (!strcmp(scenario,"idle")) {
      assert(flush_calls == 0 && value == 104 && unrefs == 5 && obj.point_count == 1);
   } else if (!strcmp(scenario,"submitted")) {
      assert(flush_calls == 0 && value == 104 && unrefs == 0 && obj.point_count == 5);
   } else {
      assert(flush_calls == 1 && value == 104 && unrefs == 5 && obj.point_count == 1);
      if (!strcmp(scenario,"retired"))
         assert(flush_group == 42);
   }
   return 0;
}
"""

with tempfile.TemporaryDirectory() as directory:
    src = Path(directory) / "query.c"
    src.write_text(program)
    exe = src.with_suffix("")
    subprocess.run(["clang", "-std=c11", "-pthread", src, "-o", exe], check=True)
    subprocess.run([exe, args.scenario], check=True)
