#include <stdarg.h>

extern int vsnprintf(char *, size_t, const char *, va_list) __printflike(3, 0);

/* Read the main thread's saved userspace stack without stopping other CPUs. */
__printflike(1, 2)
static void
violin_thread_log(const char *format, ...)
{
	char line[224];
	va_list args;
	va_start(args, format);
	vsnprintf(line, sizeof(line), format, args);
	va_end(args);
	kprintf("%s\n", line);
	/* Keep the rendered line in the persistent firehose payload across boots. */
	os_log(OS_LOG_DEFAULT, "%{public}s", line);
}

struct violin_thread_state {
	int state;
	event64_t wait_event;
	uint64_t last_run;
	uint64_t last_runnable;
};

static thread_t
violin_main_thread(task_t task)
{
	thread_t thread, main = THREAD_NULL;
	task_lock(task);
	queue_iterate(&task->threads, thread, thread_t, task_threads) {
		if (thread_get_tag(thread) & THREAD_TAG_MAINTHREAD) {
			thread_reference(thread);
			main = thread;
			break;
		}
	}
	task_unlock(task);
	return main;
}

static struct violin_thread_state
violin_thread_read_state(thread_t thread)
{
	spl_t s = splsched();
	thread_lock(thread);
	struct violin_thread_state snapshot = {
		.state = thread->state,
		.wait_event = thread->wait_event,
		.last_run = thread->last_run_time,
		.last_runnable = thread->last_made_runnable_time,
	};
	thread_unlock(thread);
	splx(s);
	return snapshot;
}

static void
violin_thread_report_images(task_t task)
{
	struct task_dyld_info dyld_info;
	mach_msg_type_number_t count = TASK_DYLD_INFO_COUNT;
	kern_return_t kr = task_info(task, TASK_DYLD_INFO, (task_info_t)&dyld_info, &count);
	if (kr != KERN_SUCCESS || dyld_info.all_image_info_format != TASK_DYLD_ALL_IMAGE_INFO_64 ||
	    dyld_info.all_image_info_size < sizeof(struct user64_dyld_all_image_infos)) {
		return;
	}
	vm_map_t map = get_task_map_reference(task);
	if (map == VM_MAP_NULL) {
		return;
	}
	struct user64_dyld_all_image_infos images;
	struct {
		uint64_t load_address;
		uint8_t uuid[16];
	} executable = { 0 };
	vm_map_switch_context_t ctx = vm_map_switch_to(map);
	int err = copyin(dyld_info.all_image_info_addr, &images, sizeof(images));
	if (!err && images.uuidArrayCount > 0) {
		err = copyin(images.uuidArray, &executable, sizeof(executable));
	}
	vm_map_switch_back(ctx);
	vm_map_deallocate(map);
	if (!err) {
		violin_thread_log("[SETTINGS_THREAD] executable=0x%llx dyld=0x%llx cache_slide=0x%llx cache_base=0x%llx",
		    executable.load_address, images.dyldImageLoadAddress, images.sharedCacheSlide,
		    images.sharedCacheBaseAddress);
	}
}

bool violin_thread_sample(task_t task, const char *name, pid_t pid, unsigned sample);

bool
violin_thread_sample(task_t task, const char *name, pid_t pid, unsigned sample)
{
	thread_t thread = violin_main_thread(task);
	if (thread == THREAD_NULL) {
		return false;
	}
	const uint64_t start = mach_absolute_time();
	const struct violin_thread_state before = violin_thread_read_state(thread);
	uintptr_t frames[32];
	struct backtrace_user_info info = BTUINFO_INIT;
	struct backtrace_control control = { .btc_user_thread = thread };
	const unsigned nframes = backtrace_user(frames, sizeof(frames) / sizeof(frames[0]), &control, &info);
	const struct violin_thread_state after = violin_thread_read_state(thread);
	const bool stable_wait = (before.state & (TH_WAIT | TH_RUN)) == TH_WAIT &&
	    before.state == after.state && before.wait_event == after.wait_event &&
	    before.last_run == after.last_run && before.last_runnable == after.last_runnable;
	violin_thread_log("[SETTINGS_THREAD] sample=%u name=%s pid=%d tid=%llu ticks=%llu duration=%llu stable_wait=%d state=0x%x wait_event=0x%llx error=%d frames=%u",
	    sample, name, pid, thread_tid(thread), start, mach_absolute_time() - start,
	    stable_wait, before.state, (unsigned long long)before.wait_event, info.btui_error, nframes);
	violin_thread_report_images(task);
	for (unsigned i = 0; i < nframes; ++i) {
		violin_thread_log("[SETTINGS_THREAD] frame=%u pc=0x%llx", i, (unsigned long long)frames[i]);
	}
	thread_deallocate(thread);
	return true;
}
