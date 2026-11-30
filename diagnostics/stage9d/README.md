# Stage-9D PanVK and Settings investigation

## PanVK timeline synchronization

A completion query synchronized the completed timeline prefix but kept the fence
payloads on short timelines. The next wait merged those fences into a new object
and performed another client-wide cache synchronization. Retiring the synchronized
payloads preserves the timeline values and avoids the duplicate operation.

The [patch](../../patches/panvk/01-retire-host-synced-fences.patch) applies at the
root of the Stage-9D board workspace with the prior query and `WAIT_ALL` changes.
The Stage-8C base branch predates the Darwin PanVK backend and the Stage-9D build
pipeline. The included test takes that backend source file as an explicit input.

```sh
python3 diagnostics/stage9d/check_sync_query.py \
  /path/to/drivers/PanvkDarwin/pan_kmod_darwin.c query_then_wait
python3 diagnostics/stage9d/check_sync_query.py \
  /path/to/drivers/PanvkDarwin/pan_kmod_darwin.c query_then_wait_pending
```

The host tests reduced the completed query-plus-wait sequence from two full
cache operations to one and retained the physical wait for a pending tail. All
12 scenarios passed, as did the three QEMU startup gates. On the tablet, the
final boot still logged 57 frame transfers of at least 33.333 ms. The slowest
transfer took 131.396 ms, including 118.356 ms waiting for the producer. A
comparable interactive frame-rate improvement has yet to be established.

## Settings main-thread sampling

The [sampler](settings/settings-thread.inc) records the main thread's saved user
stack and scheduling state to the kernel console and persistent Firehose log.
The [heartbeat](settings/settings-heartbeat.inc) targets `Preferences` on the
tablet and `launchd` under QEMU. The build and QEMU scripts use the Stage-9D
workspace layout and matching parallel-CS baseline payload. Place the four files
under `work/stage9d-settings/` in that workspace to use those scripts.

The QEMU single-thread and multi-thread TCG runs both captured a `launchd` user
stack and a stable wait. The tablet logs show Settings completed its initial
General navigation before later scene-update timeouts. A frozen Preferences
stack, second-level navigation, and scrolling still await hardware validation.
