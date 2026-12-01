#!/usr/bin/env python3
"""Regression evidence parsing and generated-XNU patch boundaries."""
import unittest

from analyze_prj067 import analyze
from apply_stage9c_xnu_hooks import patch_text, BEGIN, END


class Stage9cToolsTest(unittest.TestCase):
    def test_patch_idempotence_and_scope(self):
        original = ("before\nstatic int\nexec_extract_strings(struct image_params *imgp)\n"
                    "{\n\t/* Save space for envv[] NULL terminator */\n}\nafter\n")
        patched = patch_text(original)
        self.assertEqual(patch_text(patched), patched)
        self.assertEqual(patched.count(BEGIN), 1)
        self.assertTrue(patched.startswith("before\n"))
        self.assertTrue(patched.endswith("}\nafter\n"))
        self.assertLess(patched.index("error = violin_render_policy_env"),
                        patched.index("/* Save space for envv[] NULL terminator */"))

    def test_patch_refuses_layout_drift(self):
        for text in ("", BEGIN, END):
            with self.assertRaises(ValueError):
                patch_text(text)

    def test_runtime_evidence_is_not_initialization_or_acceptance(self):
        result = analyze(
            "[VIOLIN_RENDER_POLICY] backboardd CA_DISABLE_ASYNCHRONOUS=1\n"
            "[VIOLIN_DPU_FLIP] READY front=0x29bff000 back=0x109000000\n"
            "[VIOLIN_DPU_FLIP] ACK #240 front=0x29bff000\n"
            "[VIOLIN_HB] t=170s/300s\n"
            "[VIOLIN_HB3] disp=(cli=7,val=152,tx=152,ret=152)\n"
            "[VIOLIN_HB4] tch=(fr=896,cnt=294)\n"
            "[VIOLIN_HB] t=180s/300s\n"
            "[VIOLIN_HB3] disp=(cli=7,val=152,tx=152,ret=152)\n"
            "[VIOLIN_HB4] tch=(fr=1239,cnt=386)\n"
            "[VIOLIN_EXIT #4] pid=61 name=backboardd rv=0x6(sig=6,code=0)\n")
        self.assertEqual(result["render_policy_exec_count"], 1)
        self.assertTrue(result["dpu_ready"])
        self.assertEqual(result["dpu_acknowledged_flips_at_least"], 240)
        self.assertEqual(len(result["backboardd_abort_or_exit_lines"]), 1)
        self.assertEqual(result["touch_active_display_stagnant_intervals"], [
            {"from_s": 170, "to_s": 180, "tx": 152, "touch_delta": 92}])
        self.assertFalse(result["physical_interaction_accepted"])

    def test_ack_does_not_hide_rdma_errors(self):
        healthy = "[VIOLIN_DPU_FLIP] ACK #1 front=0x109000000 raw=0x3f rdma_irq=0x50500\n"
        self.assertEqual(analyze(healthy)["dpu_logged_rdma_error_mask"], 0)
        bad = healthy + "[VIOLIN_DPU_FLIP] ACK #2 front=0x29bff000 raw=0x3f rdma_irq=0x54501\n"
        result = analyze(bad + "[VIOLIN_DPU_FLIP] BLANK_ACK #2\n")
        self.assertEqual(result["dpu_logged_rdma_error_mask"], 0x4001)
        self.assertEqual(result["dpu_blank_ack_flip_numbers"], [2])
        self.assertEqual(len(result["dpu_ack_samples"]), 2)
        self.assertIsNone(analyze("")["dpu_logged_rdma_error_mask"])


if __name__ == "__main__":
    unittest.main()
