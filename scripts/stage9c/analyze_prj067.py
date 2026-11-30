#!/usr/bin/env python3
"""Separate PRJ-067 runtime evidence from initialization-only checks."""
import argparse
import json
from pathlib import Path
import re


def analyze(text):
    samples = []
    current = None
    for line in text.splitlines():
        t = re.search(r"\[VIOLIN_HB\] t=(\d+)s/", line)
        if t:
            current = {"t": int(t[1]), "display": {}, "touch": {}}
            samples.append(current)
        if current is not None:
            for label, key in (("disp", "display"), ("tch", "touch")):
                match = re.search(r"\b"+label+r"=\(([^)]*)\)", line)
                if match:
                    current[key] = {k: int(v, 0) for k, v in re.findall(
                        r"(\w+)=(0x[0-9a-fA-F]+|\d+)", match[1])}
    aborts = [line for line in text.splitlines()
              if "[VIOLIN_EXIT" in line and " name=backboardd " in line]
    stagnant = []
    for before, after in zip(samples, samples[1:]):
        a, b = before["display"], after["display"]
        if "tx" in a and "tx" in b and a["tx"] == b["tx"]:
            touch_a, touch_b = before["touch"], after["touch"]
            if touch_b.get("cnt", 0) > touch_a.get("cnt", 0):
                stagnant.append({"from_s": before["t"], "to_s": after["t"],
                                 "tx": b["tx"], "touch_delta": touch_b["cnt"]-touch_a.get("cnt", 0)})
    acks = [{"flip": int(n), "front": int(front,16), "raw": int(raw,16), "rdma_raw": int(rdma,16)}
            for n, front, raw, rdma in re.findall(
                r"\[VIOLIN_DPU_FLIP\] ACK #(\d+) front=(0x[0-9a-fA-F]+) raw=(0x[0-9a-fA-F]+) rdma_irq=(0x[0-9a-fA-F]+)", text)]
    # MiCode dpu_hw_rdma_path_parse_dbg_irq: low 8 and bits 14/15 are errors.
    errors = 0
    for ack in acks:
        errors |= ack["rdma_raw"] & 0xc0ff
    return {
        "render_policy_exec_count": text.count(
            "[VIOLIN_RENDER_POLICY] backboardd CA_DISABLE_ASYNCHRONOUS=1"),
        "backboardd_abort_or_exit_lines": aborts,
        "heartbeat_samples": samples,
        "touch_active_display_stagnant_intervals": stagnant,
        "dpu_ready": "[VIOLIN_DPU_FLIP] READY " in text,
        "dpu_acknowledged_flips_at_least": max(
            [int(n) for n in re.findall(r"\[VIOLIN_DPU_FLIP\] ACK #(\d+)", text)], default=0),
        "dpu_ack_samples": acks,
        "dpu_logged_rdma_error_mask": errors if acks else None,
        "dpu_blank_ack_flip_numbers": [int(n) for n in re.findall(
            r"\[VIOLIN_DPU_FLIP\] BLANK_ACK #(\d+)", text)],
        "dpu_fault_or_blocked_lines": [line for line in text.splitlines()
            if "[VIOLIN_DPU_FLIP]" in line and ("FAULT:" in line or "BLOCKED:" in line)],
        "physical_interaction_accepted": False,
        "note": "A stagnant interval is a symptom candidate; static UI can also produce no swaps. Physical tearing needs observation.",
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("log", type=Path)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    result = analyze(a.log.read_text(errors="replace"))
    a.out.write_text(json.dumps(result, indent=2)+"\n")
    print(json.dumps({k: v for k, v in result.items() if k != "heartbeat_samples"}, indent=2))


if __name__ == "__main__":
    main()
