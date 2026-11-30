struct violin_thread_target {
	const char *name;
	task_t task;
	pid_t pid;
};

static int
violin_thread_find_proc(proc_t proc, void *arg)
{
	struct violin_thread_target *target = arg;
	if (strcmp(proc_best_name(proc), target->name) != 0) {
		return PROC_RETURNED;
	}
	target->pid = proc_pid(proc);
	target->task = proc_task(proc);
	task_reference(target->task);
	return PROC_RETURNED_DONE;
}

static void
violin_thread_heartbeat(const char *name, unsigned *samples)
{
	if (*samples >= 12) {
		return;
	}
	struct violin_thread_target target = { .name = name };
	proc_iterate(PROC_ALLPROCLIST | PROC_NOWAITTRANS, violin_thread_find_proc, &target, NULL, NULL);
	if (target.task == TASK_NULL) {
		return;
	}
	extern bool violin_thread_sample(task_t task, const char *name, pid_t pid, unsigned sample);
	if (violin_thread_sample(target.task, name, target.pid, *samples + 1)) {
		++*samples;
	}
	task_deallocate(target.task);
}
