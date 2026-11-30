#!/usr/bin/env python3
"""Exercise the actual exec hook, including NCARGS accounting and retries."""
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "drivers/ViolinGopProbe/ViolinRenderPolicy.inc"

HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#define TRUE 1
#define UIO_SYSSPACE 1
#define CAST_USER_ADDR_T(x) ((uintptr_t)(x))
struct image_params {
    const char *ip_vp;
    char *ip_endargv, *ip_strendp;
    size_t ip_argspace, ip_strspace;
    int ip_envc;
};
static unsigned enabled;
static int append_error;
static int PE_parse_boot_argn(const char *key, void *p, int size) {
    assert(strcmp(key, "violin-ca-sync") == 0 && size == sizeof(enabled));
    memcpy(p, &enabled, size); return 1;
}
static const char *vnode_getname(const char *vp) { return vp; }
static void vnode_putname(const char *p) { (void)p; }
static int exec_add_user_string(struct image_params *p, uintptr_t addr, int seg, int ncargs) {
    assert(seg == UIO_SYSSPACE && ncargs == TRUE);
    if (append_error) return append_error;
    size_t n = strlen((const char *)addr) + 1;
    if (n > p->ip_argspace || n > p->ip_strspace) return E2BIG;
    memcpy(p->ip_strendp, (const void *)addr, n);
    p->ip_strendp += n; p->ip_argspace -= n; p->ip_strspace -= n;
    return 0;
}
#define kprintf(...) ((void)0)
/* ACTUAL_HOOK */
int main(void) {
    char buf[256] = "PATH=/usr/bin";
    struct image_params p;
    #define RESET() do { memset(buf,0,sizeof(buf)); memcpy(buf,"PATH=/usr/bin",14); \
        p=(struct image_params){"backboardd",buf,buf+14,242,242,1}; \
        enabled=1; append_error=0; } while(0)
    RESET(); enabled=0;
    assert(violin_render_policy_env(&p,8)==0 && p.ip_envc==1 && p.ip_strendp==buf+14);
    RESET(); p.ip_vp="SpringBoard";
    assert(violin_render_policy_env(&p,8)==0 && p.ip_envc==1);
    RESET(); p.ip_vp=NULL;
    assert(violin_render_policy_env(&p,8)==0 && p.ip_envc==1);
    RESET();
    assert(violin_render_policy_env(&p,8)==0);
    assert(p.ip_envc==2 && strcmp(buf+14,"CA_DISABLE_ASYNCHRONOUS=1")==0);
    assert(p.ip_argspace==242-strlen(buf+14)-1-8);
    size_t space=p.ip_argspace;
    assert(violin_render_policy_env(&p,8)==0 && p.ip_envc==2 && p.ip_argspace==space);
    RESET(); memcpy(buf+14,"CA_DISABLE_ASYNCHRONOUS=0",25); p.ip_strendp=buf+39; p.ip_envc=2;
    assert(violin_render_policy_env(&p,8)==0 && p.ip_envc==2 && strcmp(buf+14,"CA_DISABLE_ASYNCHRONOUS=0")==0);
    RESET(); p.ip_argspace=7;
    assert(violin_render_policy_env(&p,8)==E2BIG && p.ip_envc==1 && p.ip_strendp==buf+14);
    RESET(); p.ip_argspace=8;
    assert(violin_render_policy_env(&p,8)==E2BIG && p.ip_envc==1);
    RESET(); append_error=EFAULT;
    assert(violin_render_policy_env(&p,8)==EFAULT && p.ip_envc==1 && p.ip_argspace==242);
    RESET();
    assert(violin_render_policy_env(&p,4)==0 && p.ip_argspace==242-strlen(buf+14)-1-4);
    puts("PASS: exec policy scope, duplicate, restart, NCARGS and error propagation");
}
'''

def main():
    code = HARNESS.replace("/* ACTUAL_HOOK */", HOOK.read_text())
    with tempfile.TemporaryDirectory(prefix="violin-render-policy-") as d:
        src, binary = Path(d)/"test.c", Path(d)/"test"
        src.write_text(code)
        subprocess.run(["gcc", "-std=c11", "-g", "-Wall", "-Wextra", "-Werror",
                        "-fsanitize=address,undefined", str(src), "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True)

if __name__ == "__main__":
    main()
