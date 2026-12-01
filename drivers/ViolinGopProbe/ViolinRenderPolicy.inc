/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Included after exec_add_user_string in the generated xnu-work kern_exec.c.
 * 24A446 QuartzCore CA_DISABLE_ASYNCHRONOUS (debug flag 62) avoids the
 * software AsynchronousNode surface path implicated in PRJ-067. Opt-in,
 * backboardd only; existing environment entries keep their precedence.
 */
static int
violin_render_policy_env(struct image_params *imgp, size_t ptr_size)
{
    uint32_t enabled = 0;
    (void)PE_parse_boot_argn("violin-ca-sync", &enabled, sizeof(enabled));
    if (enabled != 1U || imgp->ip_vp == NULL) {
        return 0;
    }
    const char *name = vnode_getname(imgp->ip_vp);
    bool target = name != NULL && strcmp(name, "backboardd") == 0;
    if (name != NULL) {
        vnode_putname(name);
    }
    if (!target) {
        return 0;
    }
    static const char entry[] = "CA_DISABLE_ASYNCHRONOUS=1";
    for (const char *p = imgp->ip_endargv; p < imgp->ip_strendp; p += strlen(p) + 1) {
        if (strncmp(p, entry, sizeof(entry) - 2) == 0) {
            return 0;
        }
    }
    if (imgp->ip_argspace < ptr_size) {
        return E2BIG;
    }
    int error = exec_add_user_string(imgp, CAST_USER_ADDR_T(entry), UIO_SYSSPACE, TRUE);
    if (error != 0) {
        return error;
    }
    if (imgp->ip_argspace < ptr_size) {
        return E2BIG;
    }
    imgp->ip_argspace -= ptr_size;
    imgp->ip_envc++;
    kprintf("[VIOLIN_RENDER_POLICY] backboardd CA_DISABLE_ASYNCHRONOUS=1\n");
    return 0;
}
