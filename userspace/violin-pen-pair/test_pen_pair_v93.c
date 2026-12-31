/* SPDX-License-Identifier: BSD-2-Clause-Patent
 * Host ASan+UBSan / Clang UBSan-trap TDD for Wave 3.60 violin-pen-pair v9.3 (`ViolinPenPairCoreV93.h`).
 */
#include <assert.h>
#include <stdio.h>

#include "ViolinPenPairCoreV93.h"

int main(void)
{
    uint32_t base = 0u, v93 = 0u;
    assert(vpen_pair_core_selftest(&base) == 0 && base == 26u);
    assert(vpen_pair_core_v93_selftest(&v93) == 0 && v93 == VPEN_CORE_V93_SELFTEST_COUNT);

    /* Simulate 10 minutes with BT PoweredOff in --daemon mode: 0 fallback exits, 0 retries! */
    for (int t = 0; t <= 600; t += 15) {
        assert(vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_OFF, 60, t) == VPEN_NONPWR_PARK_PASSIVE);
    }
    /* Simulate user toggling BT ON -> NONE (resumes normal PoweredOn flow immediately) */
    assert(vpen_daemon_non_powered_action(true, VPEN_CB_STATE_POWERED_ON, 60, 605) == VPEN_NONPWR_NONE);

    printf("PASS pen_pair_v93_tdd: base=%u/26 v93=%u/32\n", base, v93);
    return 0;
}
