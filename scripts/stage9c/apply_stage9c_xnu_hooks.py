#!/usr/bin/env python3
import os
"""PRJ-067 opt-in render policy, only in generated xnu-work."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
XNU_WORK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage7j-qemu-launchd/tree/.cache/xnu-work"
BEGIN = "/* VIOLIN_STAGE9C_RENDER_POLICY_START */"
END = "/* VIOLIN_STAGE9C_RENDER_POLICY_END */"
CALL_BEGIN = "/* VIOLIN_STAGE9C_RENDER_ENV_START */"
CALL_END = "/* VIOLIN_STAGE9C_RENDER_ENV_END */"

def patch_text(text):
    for begin, end in ((BEGIN, END), (CALL_BEGIN, CALL_END)):
        if (begin in text) != (end in text):
            raise ValueError("Incomplete Stage-9C patch marker")
        text = re.sub(re.escape(begin)+r".*?"+re.escape(end)+r"\n?", "", text, flags=re.S)
    definition = "static int\nexec_extract_strings(struct image_params *imgp)"
    anchor = "\t/* Save space for envv[] NULL terminator */"
    if text.count(definition) != 1 or text.count(anchor) != 1:
        raise ValueError("Unexpected exec_extract_strings layout; refuse patch")
    helper = (ROOT / "drivers/ViolinGopProbe/ViolinRenderPolicy.inc").read_text()
    text = text.replace(definition, BEGIN+"\n"+helper+END+"\n"+definition, 1)
    call = (CALL_BEGIN+"\n\terror = violin_render_policy_env(imgp, new_ptr_size);\n"
            "\tif (error != 0) {\n\t\tgoto bad;\n\t}\n"+CALL_END+"\n")
    return text.replace(anchor, call+anchor, 1)

def main():
    p = XNU_WORK / "bsd/kern/kern_exec.c"
    before = p.read_text()
    after = patch_text(before)
    if before != after:
        p.write_text(after)
    print("kern_exec.c Stage-9C:", "UPDATED" if before != after else "UNCHANGED")

if __name__ == "__main__":
    main()
