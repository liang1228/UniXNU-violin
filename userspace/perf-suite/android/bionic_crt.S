/* SPDX-License-Identifier: MIT */
/* bionic_crt.S — Minimal AArch64 Android Bionic PIE dynamic executable CRT startup
 * and .note.android.ident (API 34) section matching AOSP bionic/libc/arch-common/bionic/.
 *
 * Calls Bionic libc.so::__libc_init(raw_args, NULL, &main, &k_bionic_structors).
 */

    .section .note.android.ident, "a", @note
    .p2align 2
    .long 8                     /* n_namesz = strlen("Android") + 1 */
    .long 4                     /* n_descsz = sizeof(uint32_t) */
    .long 1                     /* NT_ANDROID_TYPE_IDENT */
    .asciz "Android"            /* 8 bytes, already 4-byte aligned */
    .long 34                    /* Android 14 / API 34 target_sdk_version */

    .section .data.rel.ro, "aw", @progbits
    .p2align 3
k_bionic_empty_arr:
    .quad -1                    /* Bionic crtbegin sentinel */
    .quad 0                     /* Bionic crtend terminator */

    .p2align 3
k_bionic_structors:
    .quad k_bionic_empty_arr    /* preinit_array */
    .quad k_bionic_empty_arr    /* init_array */
    .quad k_bionic_empty_arr    /* fini_array */

    .text
    .p2align 2
    .global _start
    .type _start, %function
_start:
    mov x29, xzr
    mov x30, xzr
    mov x0, sp                  /* raw_args: [argc, argv..., NULL, envp..., NULL, auxv...] */
    mov x1, xzr                 /* onexit = NULL */
    adrp x2, main
    add x2, x2, :lo12:main      /* slingshot = &main */
    adrp x3, k_bionic_structors
    add x3, x3, :lo12:k_bionic_structors
    bl __libc_init
    brk #0
    .size _start, .-_start

    .section .note.GNU-stack, "", @progbits
