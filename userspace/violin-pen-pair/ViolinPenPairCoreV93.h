/* SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 * ViolinPenPairCoreV93.h — Wave 3.60 Track B (violin-pen-pair v9.3)
 *
 * Freestanding pure-C11 extension over ViolinPenPairCore.h (v9.2, 26/26) fixing
 * the 25-second `launchd` respawn loop (`#156` B5) when Bluetooth is OFF or
 * CoreBluetooth is non-PoweredOn in `--daemon` mode:
 *
 *   - `vpen_daemon_non_powered_action(daemon_mode, cb_state, wait_ready_sec, elapsed_sec)`:
 *       * `VPEN_NONPWR_PARK_PASSIVE`: In `--daemon` mode when `cb_state == PoweredOff (4)`
 *         (bluetoothd is UP, user simply has BT toggled OFF) — park IMMEDIATELY with
 *         `CBCentralManager` kept alive (`0%` CPU, `0` polling, `0` respawns!).
 *         CoreBluetooth pushes `centralManagerDidUpdateState:PoweredOn` the instant
 *         the user enables Bluetooth!
 *       * `VPEN_NONPWR_WAIT_RETRY`: While `elapsed_sec < wait_ready_sec` during early
 *         boot `Unsupported (2)` / `Unauthorized (3)` (bluetoothd still initializing).
 *       * `VPEN_NONPWR_PARK_SLOW_RETRY`: In `--daemon` mode when `Unsupported (2)` /
 *         `Unauthorized (3)` persists past `wait_ready_sec` — NEVER exit non-zero into
 *         a `25 s` `launchd` respawn storm; stay resident and re-probe calmly every
 *         `60 s` (keeping dock monitor & BannerKit pill 100% alive!).
 *       * `VPEN_NONPWR_MB_FALLBACK`: Non-daemon CLI invocations (`--scan`, `--pair-*`,
 *         `--connect-paired`) preserve 100% of v9.2's `MobileBluetooth` fallback!
 *
 * Pure freestanding C11 (`<stdbool.h>`, `<stddef.h>`, `<stdint.h>` only),
 * 0 libc/FP/heap, safe for host ASan+UBSan and `arm64e-apple-ios27.0`.
 */
#ifndef VIOLIN_PEN_PAIR_CORE_V93_H
#define VIOLIN_PEN_PAIR_CORE_V93_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "ViolinPenPairCore.h"

#ifdef __cplusplus
extern "C" {
#endif

#define VPEN_CORE_V93_ACTIVE                1u
#define VPEN_CORE_V93_SELFTEST_COUNT        32u
#define VPEN_DAEMON_SLOW_RETRY_SEC          60u

typedef enum vpen_nonpwr_action {
    VPEN_NONPWR_NONE            = 0u, /* PoweredOn / Unknown / Resetting handled separately */
    VPEN_NONPWR_WAIT_RETRY      = 1u, /* Retry CBCentralManager in 3s during --wait-ready boot window */
    VPEN_NONPWR_PARK_PASSIVE    = 2u, /* Keep CBCentralManager alive & idle (0% CPU, 0 respawn) until BT ON */
    VPEN_NONPWR_PARK_SLOW_RETRY = 3u, /* Daemon-only calm 60s re-probe for Unsupported/Unauthorized (0 respawn) */
    VPEN_NONPWR_MB_FALLBACK     = 4u  /* Non-daemon CLI: preserve v9.2 MobileBluetooth fallback */
} vpen_nonpwr_action_t;

static inline vpen_nonpwr_action_t vpen_daemon_non_powered_action(
    bool daemon_mode,
    int cb_state,
    int wait_ready_sec,
    int elapsed_sec)
{
    if (cb_state == VPEN_CB_STATE_POWERED_ON ||
        cb_state == VPEN_CB_STATE_UNKNOWN ||
        cb_state == VPEN_CB_STATE_RESETTING) {
        return VPEN_NONPWR_NONE;
    }
    if (daemon_mode) {
        /* PoweredOff means bluetoothd is already live and user has BT switched OFF:
         * park immediately with CBCentralManager kept alive so toggling BT ON wakes instantly! */
        if (cb_state == VPEN_CB_STATE_POWERED_OFF) {
            return VPEN_NONPWR_PARK_PASSIVE;
        }
        /* Unsupported / Unauthorized: retry every 3s during initial --wait-ready boot window,
         * then park on a calm 60s slow re-probe — NEVER exit non-zero into launchd respawn storm! */
        if (vpen_should_wait_cb_ready(cb_state, wait_ready_sec, elapsed_sec)) {
            return VPEN_NONPWR_WAIT_RETRY;
        }
        return VPEN_NONPWR_PARK_SLOW_RETRY;
    }
    /* Non-daemon one-shot CLI: exact v9.2 behavior */
    if (vpen_should_wait_cb_ready(cb_state, wait_ready_sec, elapsed_sec)) {
        return VPEN_NONPWR_WAIT_RETRY;
    }
    return VPEN_NONPWR_MB_FALLBACK;
}

static inline int vpen_pair_core_v93_selftest(uint32_t *passed_out)
{
    uint32_t base_pass = 0u;
    int base_rc = vpen_pair_core_selftest(&base_pass);
    if (base_rc != 0 || base_pass != 26u) {
        if (passed_out) *passed_out = base_pass;
        return base_rc ? base_rc : -99;
    }
    uint32_t pass = base_pass; /* 26/26 */

    /* 27. Daemon + PoweredOff parks immediately (even at elapsed=0 and elapsed=120 -> 0 retries, 0 respawns!) */
    if (vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_OFF, 60, 0) == VPEN_NONPWR_PARK_PASSIVE &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_OFF, 60, 120) == VPEN_NONPWR_PARK_PASSIVE &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_OFF, 0, 0) == VPEN_NONPWR_PARK_PASSIVE) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -27; }

    /* 28. Daemon + Unsupported/Unauthorized retries during --wait-ready window, then parks on slow 60s retry (NEVER exits!) */
    if (vpen_daemon_non_powered_action(true, VPEN_CB_STATE_UNSUPPORTED, 60, 10) == VPEN_NONPWR_WAIT_RETRY &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_UNSUPPORTED, 60, 60) == VPEN_NONPWR_PARK_SLOW_RETRY &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_UNAUTHORIZED, 60, 65) == VPEN_NONPWR_PARK_SLOW_RETRY) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -28; }

    /* 29. Non-daemon CLI preserves exact v9.2 wait-ready -> MobileBluetooth fallback */
    if (vpen_daemon_non_powered_action(false, VPEN_CB_STATE_POWERED_OFF, 60, 10) == VPEN_NONPWR_WAIT_RETRY &&
        vpen_daemon_non_powered_action(false, VPEN_CB_STATE_POWERED_OFF, 60, 60) == VPEN_NONPWR_MB_FALLBACK &&
        vpen_daemon_non_powered_action(false, VPEN_CB_STATE_UNSUPPORTED, 0, 0) == VPEN_NONPWR_MB_FALLBACK) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -29; }

    /* 30. PoweredOn / Unknown / Resetting return NONE (handled by normal CBCentralManager paths) */
    if (vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_ON, 60, 0) == VPEN_NONPWR_NONE &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_UNKNOWN, 60, 0) == VPEN_NONPWR_NONE &&
        vpen_daemon_non_powered_action(true, VPEN_CB_STATE_RESETTING, 60, 0) == VPEN_NONPWR_NONE &&
        vpen_daemon_non_powered_action(false, VPEN_CB_STATE_POWERED_ON, 0, 0) == VPEN_NONPWR_NONE) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -30; }

    /* 31. Daemon mode never returns MB_FALLBACK for any non-PoweredOn state (even out-of-range states) */
    if (vpen_daemon_non_powered_action(true, 99, 60, 120) == VPEN_NONPWR_PARK_SLOW_RETRY &&
        vpen_daemon_non_powered_action(true, -1, 60, 120) == VPEN_NONPWR_PARK_SLOW_RETRY) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -31; }

    /* 32. BannerKit authorized ID & infinite hold & auto-reconnect invariants preserved */
    if (vpen_is_bannerkit_authorized_id(VPEN_BANNERKIT_AUTH_BUNDLE_ID) &&
        vpen_is_daemon_signing_id(VPEN_BANNERKIT_AUTH_BUNDLE_ID) &&
        vpen_is_infinite_hold(4, true) &&
        vpen_should_auto_reconnect(true, true, false, true) &&
        !vpen_should_auto_reconnect(true, true, true, true)) {
        pass++;
    } else { if (passed_out) *passed_out = pass; return -32; }

    if (passed_out) *passed_out = pass;
    return (pass == VPEN_CORE_V93_SELFTEST_COUNT) ? 0 : -100;
}

#ifdef __cplusplus
}
#endif

#endif /* VIOLIN_PEN_PAIR_CORE_V93_H */
