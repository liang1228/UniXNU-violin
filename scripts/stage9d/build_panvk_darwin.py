#!/usr/bin/env python3
"""Patch and cross-compile Mesa PanVK v13 (Immortalis-G925 MC16) for arm64e-apple-ios27.0
natively on WSL Linux using our host-built mesa_clc/vtn_bindgen2/panfrost_compile tools
and the native Darwin IOKit KMD backend (pan_kmod_darwin.c).

Outputs (never committed, strictly under ${UNIXNU_OUT_DIR:-./out}/stage9d-mali-metal/panvk/):
  - libvulkan_panfrost.dylib (arm64e, stripped, weak-imports self-bound, 4 KiB ad-hoc signed)
  - panvk-build-info.json (CDHash, Mach-O UUID, sha256)
Also exports the clean Mesa git diff to source/UniXNU-violin/patches/mesa/panvk-darwin-kmd.patch.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
VIOLIN = SCRIPT_DIR.parents[1]
SOURCE_ROOT = VIOLIN.parent
UNIXNU = SOURCE_ROOT / "UniXNU"
COMMON = SOURCE_ROOT / "UniXNU-xring-o1-common"

MESA_SRC = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9c-mali-metal/src/mesa"
HOST_TOOLS_BUILD = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/mesa-host-tools"
HOST_BIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/host-tools/bin"
OUT_BUILD = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/mesa-panvk-ios27"
OUT_DIR = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage9d-mali-metal/panvk"

TOOLCHAIN = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "toolchain-arm64e"
LLVM_BIN = TOOLCHAIN / "llvm/bin"
CLT_BIN = TOOLCHAIN / "CommandLineTools/usr/bin"
SDK = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore/sdk/iPhoneOS16.5.sdk"
LDID_HOST = Path(os.environ.get("UNIXNU_OUT_DIR", "./out")) / "stage8f-wallpaper-trollstore/host-ldid/ldid-host"
ABI_DIR = COMMON / "drivers/XringMaliCsf"
KMOD_DARWIN_SRC = VIOLIN / "drivers/PanvkDarwin/pan_kmod_darwin.c"
PATCH_EXPORT = VIOLIN / "patches/mesa/panvk-darwin-kmd.patch"


def patch_file(path: Path, old: str, new: str, marker: str) -> bool:
    txt = path.read_text(encoding="utf-8")
    if marker in txt:
        return False
    assert old in txt, f"Anchor not found in {path}:\n{old[:240]}"
    assert txt.count(old) == 1, f"Anchor appeared {txt.count(old)} times in {path}"
    path.write_text(txt.replace(old, new, 1), encoding="utf-8")
    print(f"  patched {path.relative_to(MESA_SRC)}", flush=True)
    return True


def apply_mesa_darwin_hooks():
    """Apply minimal, surgical Darwin KMD hooks to MESA_SRC (idempotent)."""
    print("Applying PanVK v13 Darwin KMD hooks to Mesa...", flush=True)

    # 0. Copy pan_kmod_darwin.c (LF normalized)
    dst_kmod = MESA_SRC / "src/panfrost/lib/kmod/pan_kmod_darwin.c"
    raw = KMOD_DARWIN_SRC.read_bytes().replace(b"\r\n", b"\n")
    if not dst_kmod.is_file() or dst_kmod.read_bytes() != raw:
        dst_kmod.write_bytes(raw)
        print(f"  copied {dst_kmod.relative_to(MESA_SRC)} ({len(raw)} B)", flush=True)

    # 1. meson.options: add pan-darwin-abi-dir
    patch_file(
        MESA_SRC / "meson.options",
        "option(\n  'panfrost-rust',",
        "option(\n  'pan-darwin-abi-dir',\n  type : 'string',\n  value : '',\n"
        "  description : 'Directory holding XringMaliCsfABI.h for PanVK Darwin KMD backend',\n)\n\n"
        "option(\n  'panfrost-rust',",
        "'pan-darwin-abi-dir'",
    )

    # 2. src/vulkan/runtime/meson.build: compile vk_drm_syncobj.c on Darwin PanVK without libdrm
    patch_file(
        MESA_SRC / "src/vulkan/runtime/meson.build",
        "if dep_libdrm.found()\n  vulkan_lite_runtime_files += files('vk_drm_syncobj.c')\n  vulkan_lite_runtime_deps += dep_libdrm\nendif",
        "if dep_libdrm.found() or (with_panfrost_vk and host_machine.system() == 'darwin')\n"
        "  vulkan_lite_runtime_files += files('vk_drm_syncobj.c')\n"
        "  vulkan_lite_runtime_deps += dep_libdrm\nendif",
        "with_panfrost_vk and host_machine.system() == 'darwin'",
    )

    # 3. src/vulkan/runtime/vk_drm_syncobj.c: guard <xf86drm.h> when !HAVE_LIBDRM
    patch_file(
        MESA_SRC / "src/vulkan/runtime/vk_drm_syncobj.c",
        "#include <sched.h>\n#include <xf86drm.h>",
        "#include <sched.h>\n#ifdef HAVE_LIBDRM\n#include <xf86drm.h>\n#endif",
        "#ifdef HAVE_LIBDRM\n#include <xf86drm.h>",
    )

    # 4. src/panfrost/lib/kmod/meson.build: Darwin builds pan_kmod.c + pan_kmod_darwin.c
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/meson.build",
        "libpankmod_lib_code = [\n  'pan_kmod.c',\n  'panfrost_kmod.c',\n  'panthor_kmod.c',\n]",
        "if host_machine.system() == 'darwin'\n"
        "  libpankmod_lib_code = [\n    'pan_kmod.c',\n    'pan_kmod_darwin.c',\n  ]\n"
        "  libpankmod_lib_args += '-DPAN_KMOD_DARWIN'\n"
        "  if get_option('pan-darwin-abi-dir') != ''\n"
        "    libpankmod_lib_inc += include_directories(get_option('pan-darwin-abi-dir'), is_system : false)\n"
        "  endif\n"
        "else\n"
        "  libpankmod_lib_code = [\n    'pan_kmod.c',\n    'panfrost_kmod.c',\n    'panthor_kmod.c',\n  ]\n"
        "endif",
        "pan_kmod_darwin.c",
    )

    # 5. src/panfrost/lib/kmod/pan_kmod.h: Darwin xf86drm guard, pan_darwin_ioctl, bo_munmap, bo_import_host
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.h",
        "#include <unistd.h>\n#include <xf86drm.h>",
        "#include <unistd.h>\n#ifdef __APPLE__\ntypedef void *drmDevicePtr;\n#else\n#include <xf86drm.h>\n#endif",
        "typedef void *drmDevicePtr;",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.h",
        "   /* Map the buffer object to device memory. */\n"
        "   void *(*bo_mmap)(struct pan_kmod_bo *bo, int prot, int flags, void *host_addr);",
        "   /* Map the buffer object to device memory. */\n"
        "   void *(*bo_mmap)(struct pan_kmod_bo *bo, int prot, int flags, void *host_addr);\n\n"
        "   /* Optional custom unmap hook (used on Darwin for IOConnectUnmapMemory64 / host imports). */\n"
        "   int (*bo_munmap)(struct pan_kmod_bo *bo, void *addr);",
        "(*bo_munmap)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.h",
        "#define pan_kmod_ioctl(fd, op, arg)                                          \\\n"
        "   ({                                                                        \\\n"
        "      PAN_TRACE_SCOPE(PAN_TRACE_LIB_KMOD, \"pan_kmod_ioctl op=\" #op);         \\\n"
        "      drmIoctl(fd, op, arg);                                                 \\\n"
        "   })",
        "#ifdef __APPLE__\n"
        "int pan_darwin_ioctl(int fd, unsigned long request, void *arg);\n"
        "struct pan_kmod_bo *pan_darwin_bo_import_host(struct pan_kmod_dev *dev, void *host_ptr, uint64_t size);\n"
        "#define pan_kmod_ioctl(fd, op, arg)                                          \\\n"
        "   ({                                                                        \\\n"
        "      PAN_TRACE_SCOPE(PAN_TRACE_LIB_KMOD, \"pan_kmod_ioctl op=\" #op);         \\\n"
        "      pan_darwin_ioctl(fd, op, arg);                                         \\\n"
        "   })\n"
        "#else\n"
        "#define pan_kmod_ioctl(fd, op, arg)                                          \\\n"
        "   ({                                                                        \\\n"
        "      PAN_TRACE_SCOPE(PAN_TRACE_LIB_KMOD, \"pan_kmod_ioctl op=\" #op);         \\\n"
        "      drmIoctl(fd, op, arg);                                                 \\\n"
        "   })\n"
        "#endif",
        "pan_darwin_ioctl(",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.h",
        "   return host_addr;\n}\n\nstatic inline bool\npan_kmod_can_sync_bo_map_from_userland",
        "   return host_addr;\n}\n\nstatic inline int\npan_kmod_bo_munmap(struct pan_kmod_bo *bo, void *addr)\n{\n"
        "   if (bo->dev->ops->bo_munmap)\n      return bo->dev->ops->bo_munmap(bo, addr);\n"
        "   return os_munmap(addr, bo->size);\n}\n\nstatic inline bool\npan_kmod_can_sync_bo_map_from_userland",
        "pan_kmod_bo_munmap(",
    )

    # 6. src/panfrost/lib/kmod/pan_kmod_backend.h: guard drmGetVersion on Darwin
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod_backend.h",
        "static inline bool\npan_kmod_drm_drv_match(int fd, char *drv_name, struct pan_kmod_driver *drv_info)",
        "#ifdef HAVE_LIBDRM\nstatic inline bool\npan_kmod_drm_drv_match(int fd, char *drv_name, struct pan_kmod_driver *drv_info)",
        "#ifdef HAVE_LIBDRM\nstatic inline bool\npan_kmod_drm_drv_match",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod_backend.h",
        "   drmFreeVersion(version);\n   return ret;\n}",
        "   drmFreeVersion(version);\n   return ret;\n}\n#endif",
        "   drmFreeVersion(version);\n   return ret;\n}\n#endif",
    )

    # 7. src/panfrost/lib/kmod/pan_kmod.c: register pan_darwin_kmod_ops on __APPLE__
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.c",
        "#include <string.h>\n#include <xf86drm.h>",
        "#include <string.h>\n#ifndef __APPLE__\n#include <xf86drm.h>\n#endif",
        "#ifndef __APPLE__\n#include <xf86drm.h>",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.c",
        "extern const struct pan_kmod_ops panfrost_kmod_ops;\n"
        "extern const struct pan_kmod_ops panthor_kmod_ops;",
        "#ifdef __APPLE__\n"
        "extern const struct pan_kmod_ops pan_darwin_kmod_ops;\n"
        "#else\n"
        "extern const struct pan_kmod_ops panfrost_kmod_ops;\n"
        "extern const struct pan_kmod_ops panthor_kmod_ops;\n"
        "#endif",
        "pan_darwin_kmod_ops",
    )
    patch_file(
        MESA_SRC / "src/panfrost/lib/kmod/pan_kmod.c",
        "} backends[] = {\n"
        "   {\n"
        "      \"panfrost\",\n"
        "      &panfrost_kmod_ops,\n"
        "   },\n"
        "   {\n"
        "      \"panthor\",\n"
        "      &panthor_kmod_ops,\n"
        "   },",
        "} backends[] = {\n"
        "#ifdef __APPLE__\n"
        "   {\n"
        "      \"pan_darwin\",\n"
        "      &pan_darwin_kmod_ops,\n"
        "   },\n"
        "#else\n"
        "   {\n"
        "      \"panfrost\",\n"
        "      &panfrost_kmod_ops,\n"
        "   },\n"
        "   {\n"
        "      \"panthor\",\n"
        "      &panthor_kmod_ops,\n"
        "   },\n"
        "#endif",
        "\"pan_darwin\"",
    )

    # 8. src/panfrost/vulkan/meson.build: Darwin builds only arch 13 + dynamic_lookup for weak entrypoints
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/meson.build",
        "foreach arch : [6, 7, 10, 11, 12, 13, 14]",
        "_panvk_archs = host_machine.system() == 'darwin' ? [13] : [6, 7, 10, 11, 12, 13, 14]\n"
        "foreach arch : _panvk_archs",
        "_panvk_archs",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/meson.build",
        "  link_args : [vulkan_icd_link_args, ld_args_bsymbolic, ld_args_gc_sections, ld_args_build_id],",
        "  link_args : [vulkan_icd_link_args, ld_args_bsymbolic, ld_args_gc_sections, ld_args_build_id] + "
        "(host_machine.system() == 'darwin' ? ['-Wl,-undefined,dynamic_lookup', '-Wl,-fixup_chains'] : []),",
        "-Wl,-fixup_chains",
    )

    # 9. src/panfrost/vulkan/panvk_macros.h: arch 13 only dispatch on Darwin
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_macros.h",
        "#define panvk_arch_dispatch(arch, name, ...)                                   \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 6:                                                                  \\\n"
        "         panvk_arch_name(name, v6)(__VA_ARGS__);                               \\\n"
        "         break;                                                                \\\n"
        "      case 7:                                                                  \\\n"
        "         panvk_arch_name(name, v7)(__VA_ARGS__);                               \\\n"
        "         break;                                                                \\\n"
        "      case 10:                                                                 \\\n"
        "         panvk_arch_name(name, v10)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 11:                                                                 \\\n"
        "         panvk_arch_name(name, v11)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 12:                                                                 \\\n"
        "         panvk_arch_name(name, v12)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 13:                                                                 \\\n"
        "         panvk_arch_name(name, v13)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 14:                                                                 \\\n"
        "         panvk_arch_name(name, v14)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)",
        "#ifdef __APPLE__\n"
        "#define panvk_arch_dispatch(arch, name, ...)                                   \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 13:                                                                 \\\n"
        "         panvk_arch_name(name, v13)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)\n"
        "#else\n"
        "#define panvk_arch_dispatch(arch, name, ...)                                   \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 6:                                                                  \\\n"
        "         panvk_arch_name(name, v6)(__VA_ARGS__);                               \\\n"
        "         break;                                                                \\\n"
        "      case 7:                                                                  \\\n"
        "         panvk_arch_name(name, v7)(__VA_ARGS__);                               \\\n"
        "         break;                                                                \\\n"
        "      case 10:                                                                 \\\n"
        "         panvk_arch_name(name, v10)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 11:                                                                 \\\n"
        "         panvk_arch_name(name, v11)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 12:                                                                 \\\n"
        "         panvk_arch_name(name, v12)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 13:                                                                 \\\n"
        "         panvk_arch_name(name, v13)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      case 14:                                                                 \\\n"
        "         panvk_arch_name(name, v14)(__VA_ARGS__);                              \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)\n"
        "#endif",
        "#ifdef __APPLE__\n#define panvk_arch_dispatch",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_macros.h",
        "#define panvk_arch_dispatch_ret(arch, name, ret, ...)                          \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 6:                                                                  \\\n"
        "         ret = panvk_arch_name(name, v6)(__VA_ARGS__);                         \\\n"
        "         break;                                                                \\\n"
        "      case 7:                                                                  \\\n"
        "         ret = panvk_arch_name(name, v7)(__VA_ARGS__);                         \\\n"
        "         break;                                                                \\\n"
        "      case 10:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v10)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 11:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v11)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 12:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v12)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 13:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v13)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 14:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v14)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)",
        "#ifdef __APPLE__\n"
        "#define panvk_arch_dispatch_ret(arch, name, ret, ...)                          \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 13:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v13)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)\n"
        "#else\n"
        "#define panvk_arch_dispatch_ret(arch, name, ret, ...)                          \\\n"
        "   do {                                                                        \\\n"
        "      switch (arch) {                                                          \\\n"
        "      case 6:                                                                  \\\n"
        "         ret = panvk_arch_name(name, v6)(__VA_ARGS__);                         \\\n"
        "         break;                                                                \\\n"
        "      case 7:                                                                  \\\n"
        "         ret = panvk_arch_name(name, v7)(__VA_ARGS__);                         \\\n"
        "         break;                                                                \\\n"
        "      case 10:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v10)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 11:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v11)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 12:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v12)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 13:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v13)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      case 14:                                                                 \\\n"
        "         ret = panvk_arch_name(name, v14)(__VA_ARGS__);                        \\\n"
        "         break;                                                                \\\n"
        "      default:                                                                 \\\n"
        "         UNREACHABLE(\"Unsupported architecture\");                              \\\n"
        "      }                                                                        \\\n"
        "   } while (0)\n"
        "#endif",
        "#ifdef __APPLE__\n#define panvk_arch_dispatch_ret",
    )

    # 10. src/panfrost/vulkan/panvk_instance.c: Darwin enumerate + 16-byte LC_UUID build-id + PUBLIC vkGetInstanceProcAddr
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_instance.c",
        "   unsigned build_id_len = build_id_length(note);\n"
        "   if (build_id_len < BUILD_ID_EXPECTED_HASH_LENGTH) {",
        "   unsigned build_id_len = build_id_length(note);\n"
        "   /* Mach-O identifies a build with its 16-byte LC_UUID; ELF uses 20-byte SHA-1. */\n"
        "   if (build_id_len < (DETECT_OS_APPLE ? 16u : BUILD_ID_EXPECTED_HASH_LENGTH)) {",
        "DETECT_OS_APPLE ? 16u : BUILD_ID_EXPECTED_HASH_LENGTH",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_instance.c",
        "   instance->vk.physical_devices.try_create_for_drm =\n"
        "      panvk_physical_device_try_create;",
        "#ifdef __APPLE__\n"
        "   instance->vk.physical_devices.enumerate = panvk_enumerate_darwin_physical_devices;\n"
        "#else\n"
        "   instance->vk.physical_devices.try_create_for_drm =\n"
        "      panvk_physical_device_try_create;\n"
        "#endif",
        "panvk_enumerate_darwin_physical_devices",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_instance.c",
        "static void\npanvk_destroy_physical_device(struct vk_physical_device *device)",
        "#ifdef __APPLE__\n"
        "static VkResult\n"
        "panvk_enumerate_darwin_physical_devices(struct vk_instance *vk_instance)\n"
        "{\n"
        "   struct vk_physical_device *pdev = NULL;\n"
        "   VkResult res = panvk_physical_device_try_create(vk_instance, NULL, &pdev);\n"
        "   if (res == VK_ERROR_INCOMPATIBLE_DRIVER)\n"
        "      return VK_SUCCESS;\n"
        "   if (res != VK_SUCCESS)\n"
        "      return res;\n"
        "   list_addtail(&pdev->link, &vk_instance->physical_devices.list);\n"
        "   return VK_SUCCESS;\n"
        "}\n"
        "#endif\n\n"
        "static void\npanvk_destroy_physical_device(struct vk_physical_device *device)",
        "panvk_enumerate_darwin_physical_devices(struct vk_instance",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_instance.c",
        "PUBLIC\nVKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL\nvk_icdGetInstanceProcAddr(VkInstance instance, const char *pName)\n{\n   return panvk_GetInstanceProcAddr(instance, pName);\n}",
        "PUBLIC\nVKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL\nvk_icdGetInstanceProcAddr(VkInstance instance, const char *pName)\n{\n   return panvk_GetInstanceProcAddr(instance, pName);\n}\n\n"
        "#ifdef __APPLE__\n"
        "PUBLIC\nVKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL\nvkGetInstanceProcAddr(VkInstance instance, const char *pName)\n{\n   return panvk_GetInstanceProcAddr(instance, pName);\n}\n"
        "#endif",
        "vkGetInstanceProcAddr(VkInstance instance",
    )

    # 11. src/panfrost/vulkan/panvk_physical_device.c: Darwin create_kmod_dev & get_drm_device_ids
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "static VkResult\ncreate_kmod_dev(struct panvk_physical_device *device,\n                const struct panvk_instance *instance, drmDevicePtr drm_device)\n{",
        "static VkResult\ncreate_kmod_dev(struct panvk_physical_device *device,\n                const struct panvk_instance *instance, drmDevicePtr drm_device)\n{\n"
        "#ifdef __APPLE__\n"
        "   (void)drm_device;\n"
        "   uint32_t flags = 0;\n"
        "   device->kmod.dev = pan_kmod_dev_create(-1, flags, &instance->kmod.allocator);\n"
        "   if (!device->kmod.dev)\n"
        "      return VK_ERROR_INCOMPATIBLE_DRIVER;\n"
        "   return VK_SUCCESS;\n"
        "#else",
        "#ifdef __APPLE__\n   (void)drm_device;",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "   if (PANVK_DEBUG(STARTUP))\n      mesa_logi(\"Found compatible device '%s'.\", path);\n\n   return VK_SUCCESS;\n}",
        "   if (PANVK_DEBUG(STARTUP))\n      mesa_logi(\"Found compatible device '%s'.\", path);\n\n   return VK_SUCCESS;\n#endif\n}",
        "Found compatible device '%s'.\", path);\n\n   return VK_SUCCESS;\n#endif",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "static VkResult\nget_drm_device_ids(struct panvk_physical_device *device,\n                   const struct panvk_instance *instance,\n                   drmDevicePtr drm_device)\n{",
        "static VkResult\nget_drm_device_ids(struct panvk_physical_device *device,\n                   const struct panvk_instance *instance,\n                   drmDevicePtr drm_device)\n{\n"
        "#ifdef __APPLE__\n"
        "   (void)device; (void)instance; (void)drm_device;\n"
        "   return VK_SUCCESS;\n"
        "#else",
        "(void)device; (void)instance; (void)drm_device;",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "      device->drm.primary_rdev = st.st_rdev;\n   }\n\n   return VK_SUCCESS;\n}",
        "      device->drm.primary_rdev = st.st_rdev;\n   }\n\n   return VK_SUCCESS;\n#endif\n}",
        "device->drm.primary_rdev = st.st_rdev;\n   }\n\n   return VK_SUCCESS;\n#endif",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "   const VkExternalMemoryHandleTypeFlags supported_handle_types =\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT |\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;\n\n"
        "   if (!(handleType & supported_handle_types)) {",
        "#ifdef __APPLE__\n"
        "   if (handleType == VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT) {\n"
        "      if (pImageFormatInfo->type != VK_IMAGE_TYPE_2D)\n"
        "         return VK_ERROR_FORMAT_NOT_SUPPORTED;\n"
        "      *external_properties = (VkExternalMemoryProperties){\n"
        "         .externalMemoryFeatures = VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT,\n"
        "         .exportFromImportedHandleTypes = 0,\n"
        "         .compatibleHandleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT,\n"
        "      };\n"
        "      return VK_SUCCESS;\n"
        "   }\n"
        "#endif\n"
        "   const VkExternalMemoryHandleTypeFlags supported_handle_types =\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT |\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;\n\n"
        "   if (!(handleType & supported_handle_types)) {",
        "handleType == VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_physical_device.c",
        "   const VkExternalMemoryHandleTypeFlags supported_handle_types =\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT |\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;\n\n"
        "   /* From the Vulkan 1.3.298 spec:",
        "#ifdef __APPLE__\n"
        "   if (pExternalBufferInfo->handleType ==\n"
        "       VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT) {\n"
        "      pExternalBufferProperties->externalMemoryProperties =\n"
        "         (VkExternalMemoryProperties){\n"
        "            .externalMemoryFeatures = VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT,\n"
        "            .exportFromImportedHandleTypes = 0,\n"
        "            .compatibleHandleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT,\n"
        "         };\n"
        "      return;\n"
        "   }\n"
        "#endif\n"
        "   const VkExternalMemoryHandleTypeFlags supported_handle_types =\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_OPAQUE_FD_BIT |\n"
        "      VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT;\n\n"
        "   /* From the Vulkan 1.3.298 spec:",
        "pExternalBufferInfo->handleType ==\n       VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT",
    )

    # 12. src/panfrost/vulkan/panvk_vX_physical_device.c: sysmacros, EXT_external_memory_host, alignment=4096
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_physical_device.c",
        "#include <sys/sysmacros.h>",
        "#ifdef __APPLE__\n#include <sys/types.h>\n#else\n#include <sys/sysmacros.h>\n#endif",
        "#ifdef __APPLE__\n#include <sys/types.h>",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_physical_device.c",
        "      .EXT_external_memory_dma_buf = true,",
        "#ifdef __APPLE__\n"
        "      .EXT_external_memory_dma_buf = false,\n"
        "      .EXT_external_memory_host = true,\n"
        "#else\n"
        "      .EXT_external_memory_dma_buf = true,\n"
        "#endif",
        ".EXT_external_memory_host = true",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_physical_device.c",
        "      .EXT_physical_device_drm = true,",
        "#ifdef __APPLE__\n      .EXT_physical_device_drm = false,\n#else\n      .EXT_physical_device_drm = true,\n#endif",
        ".EXT_physical_device_drm = false",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_physical_device.c",
        "      .maxMemoryAllocationCount = UINT32_MAX,",
        "      .maxMemoryAllocationCount = UINT32_MAX,\n"
        "      .minImportedHostPointerAlignment = 4096,",
        ".minImportedHostPointerAlignment = 4096",
    )

    # 13. src/panfrost/vulkan/panvk_device_memory.c: host pointer import + GetMemoryHostPointerPropertiesEXT + bo_munmap
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_device_memory.c",
        "   const VkImportMemoryFdInfoKHR *fd_info =\n"
        "      vk_find_struct_const(pAllocateInfo->pNext, IMPORT_MEMORY_FD_INFO_KHR);\n\n"
        "   if (fd_info && !fd_info->handleType)\n"
        "      fd_info = NULL;\n\n"
        "   if (fd_info) {",
        "   const VkImportMemoryFdInfoKHR *fd_info =\n"
        "      vk_find_struct_const(pAllocateInfo->pNext, IMPORT_MEMORY_FD_INFO_KHR);\n"
        "   const VkImportMemoryHostPointerInfoEXT *host_info =\n"
        "      vk_find_struct_const(pAllocateInfo->pNext, IMPORT_MEMORY_HOST_POINTER_INFO_EXT);\n\n"
        "   if (fd_info && !fd_info->handleType)\n"
        "      fd_info = NULL;\n"
        "   if (host_info && !host_info->handleType)\n"
        "      host_info = NULL;\n\n"
        "   if (host_info) {\n"
        "#ifdef __APPLE__\n"
        "      if (host_info->handleType != VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT ||\n"
        "          (((uintptr_t)host_info->pHostPointer | pAllocateInfo->allocationSize) & 4095ULL)) {\n"
        "         result = panvk_error(device, VK_ERROR_INVALID_EXTERNAL_HANDLE);\n"
        "         goto err_destroy_mem;\n"
        "      }\n"
        "      mem->bo = pan_darwin_bo_import_host(device->kmod.dev, host_info->pHostPointer,\n"
        "                                          pAllocateInfo->allocationSize);\n"
        "      if (!mem->bo) {\n"
        "         result = panvk_error(device, VK_ERROR_INVALID_EXTERNAL_HANDLE);\n"
        "         goto err_destroy_mem;\n"
        "      }\n"
        "#else\n"
        "      result = panvk_error(device, VK_ERROR_INVALID_EXTERNAL_HANDLE);\n"
        "      goto err_destroy_mem;\n"
        "#endif\n"
        "   } else if (fd_info) {",
        "IMPORT_MEMORY_HOST_POINTER_INFO_EXT",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_device_memory.c",
        "      if (mem->debug.host_mapping)\n"
        "         os_munmap(mem->debug.host_mapping, pan_kmod_bo_size(mem->bo));\n"
        "   }\n\n"
        "   if (mem->addr.host) {\n"
        "      ASSERTED int ret = os_munmap(mem->addr.host, pan_kmod_bo_size(mem->bo));\n"
        "      assert(!ret);\n"
        "   }",
        "      if (mem->debug.host_mapping)\n"
        "         pan_kmod_bo_munmap(mem->bo, mem->debug.host_mapping);\n"
        "   }\n\n"
        "   if (mem->addr.host) {\n"
        "      ASSERTED int ret = pan_kmod_bo_munmap(mem->bo, mem->addr.host);\n"
        "      assert(!ret);\n"
        "   }",
        "pan_kmod_bo_munmap(mem->bo, mem->addr.host)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_device_memory.c",
        "   } else {\n"
        "      ASSERTED int ret = os_munmap(mem->addr.host, pan_kmod_bo_size(mem->bo));\n"
        "      assert(!ret);\n"
        "   }\n\n"
        "   mem->addr.host = NULL;",
        "   } else {\n"
        "      ASSERTED int ret = pan_kmod_bo_munmap(mem->bo, mem->addr.host);\n"
        "      assert(!ret);\n"
        "   }\n\n"
        "   mem->addr.host = NULL;",
        "pan_kmod_bo_munmap(mem->bo, mem->addr.host);\n      assert(!ret);\n   }\n\n   mem->addr.host = NULL;",
    )
    # Append panvk_GetMemoryHostPointerPropertiesEXT at end of panvk_device_memory.c
    dm_p = MESA_SRC / "src/panfrost/vulkan/panvk_device_memory.c"
    dm_txt = dm_p.read_text(encoding="utf-8")
    if "panvk_GetMemoryHostPointerPropertiesEXT" not in dm_txt:
        dm_txt += (
            "\nVKAPI_ATTR VkResult VKAPI_CALL\n"
            "panvk_GetMemoryHostPointerPropertiesEXT(\n"
            "   VkDevice _device,\n"
            "   VkExternalMemoryHandleTypeFlagBits handleType,\n"
            "   const void *pHostPointer,\n"
            "   VkMemoryHostPointerPropertiesEXT *pMemoryHostPointerProperties)\n"
            "{\n"
            "   VK_FROM_HANDLE(panvk_device, device, _device);\n"
            "   struct panvk_physical_device *pdev =\n"
            "      to_panvk_physical_device(device->vk.physical);\n"
            "   if (handleType != VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT ||\n"
            "       ((uintptr_t)pHostPointer & 4095ULL))\n"
            "      return panvk_error(device, VK_ERROR_INVALID_EXTERNAL_HANDLE);\n"
            "   uint32_t bits = 0;\n"
            "   for (uint32_t i = 0; i < pdev->memory.type_count; i++) {\n"
            "      if (pdev->memory.types[i].propertyFlags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT)\n"
            "         bits |= (1u << i);\n"
            "   }\n"
            "   if (!bits)\n"
            "      bits = BITFIELD_MASK(pdev->memory.type_count);\n"
            "   pMemoryHostPointerProperties->memoryTypeBits = bits;\n"
            "   return VK_SUCCESS;\n"
            "}\n"
        )
        dm_p.write_text(dm_txt, encoding="utf-8")
        print("  appended panvk_GetMemoryHostPointerPropertiesEXT to panvk_device_memory.c", flush=True)

    # 14. Replace remaining os_munmap on kmod BOs with pan_kmod_bo_munmap
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_priv_bo.c",
        "   if (priv_bo->addr.host) {\n      ret = os_munmap(priv_bo->addr.host, pan_kmod_bo_size(bo));\n      assert(!ret);\n   }",
        "   if (priv_bo->addr.host) {\n      ret = pan_kmod_bo_munmap(bo, priv_bo->addr.host);\n      assert(!ret);\n   }",
        "pan_kmod_bo_munmap(bo, priv_bo->addr.host)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_priv_bo.c",
        "   if (priv_bo->addr.host) {\n      ret = os_munmap(priv_bo->addr.host, pan_kmod_bo_size(priv_bo->bo));\n      assert(!ret);\n   }",
        "   if (priv_bo->addr.host) {\n      ret = pan_kmod_bo_munmap(priv_bo->bo, priv_bo->addr.host);\n      assert(!ret);\n   }",
        "pan_kmod_bo_munmap(priv_bo->bo, priv_bo->addr.host)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/csf/panvk_vX_gpu_queue.c",
        "   if (ringbuf->addr.host) {\n      ASSERTED int ret =\n         os_munmap(ringbuf->addr.host, ringbuf->size);\n      assert(!ret);\n   }",
        "   if (ringbuf->addr.host) {\n      ASSERTED int ret =\n         pan_kmod_bo_munmap(ringbuf->bo, ringbuf->addr.host);\n      assert(!ret);\n   }",
        "pan_kmod_bo_munmap(ringbuf->bo, ringbuf->addr.host)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/csf/panvk_vX_gpu_queue.c",
        "   if (subq->tracebuf.addr.host) {\n      ASSERTED int ret =\n         os_munmap(subq->tracebuf.addr.host, subq->tracebuf.size);\n      assert(!ret);\n   }",
        "   if (subq->tracebuf.addr.host) {\n      ASSERTED int ret =\n         pan_kmod_bo_munmap(subq->tracebuf.bo, subq->tracebuf.addr.host);\n      assert(!ret);\n   }",
        "pan_kmod_bo_munmap(subq->tracebuf.bo, subq->tracebuf.addr.host)",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_host_copy.c",
        "os_munmap(plane_ptrs[i], pan_kmod_bo_size(img->planes[i].mem->bo));",
        "pan_kmod_bo_munmap(img->planes[i].mem->bo, plane_ptrs[i]);",
        "pan_kmod_bo_munmap(img->planes[i].mem->bo, plane_ptrs[i])",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_image.c",
        "int ret = os_munmap(cpu_map, pan_kmod_bo_size(mem->bo));",
        "int ret = pan_kmod_bo_munmap(mem->bo, cpu_map);",
        "pan_kmod_bo_munmap(mem->bo, cpu_map)",
    )

    # 15. panvk_vX_device.c: avoid os_dupfd_cloexec on Darwin synthetic fd
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_device.c",
        "   device->kmod.dev = pan_kmod_dev_create(\n"
        "      os_dupfd_cloexec(physical_device->kmod.dev->fd),\n"
        "      physical_device->kmod.dev->flags, &device->kmod.allocator);",
        "#ifdef __APPLE__\n"
        "   device->kmod.dev = pan_kmod_dev_create(\n"
        "      -1, physical_device->kmod.dev->flags, &device->kmod.allocator);\n"
        "#else\n"
        "   device->kmod.dev = pan_kmod_dev_create(\n"
        "      os_dupfd_cloexec(physical_device->kmod.dev->fd),\n"
        "      physical_device->kmod.dev->flags, &device->kmod.allocator);\n"
        "#endif",
        "pan_kmod_dev_create(\n      -1, physical_device->kmod.dev->flags",
    )

    # 16. panvk_wsi.c: guard drmGetDevice2 on Darwin
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_wsi.c",
        "static bool\npanvk_can_present_on_device(VkPhysicalDevice pdevice, int fd)\n{",
        "static bool\npanvk_can_present_on_device(VkPhysicalDevice pdevice, int fd)\n{\n"
        "#ifdef __APPLE__\n"
        "   (void)pdevice; (void)fd;\n"
        "   return false;\n"
        "#else",
        "(void)pdevice; (void)fd;\n   return false;",
    )
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_wsi.c",
        "   drmFreeDevice(&device);\n\n   return match;\n}",
        "   drmFreeDevice(&device);\n\n   return match;\n#endif\n}",
        "drmFreeDevice(&device);\n\n   return match;\n#endif",
    )

    # 17. vk_image.{h,c}: expose drm_format_mod on Apple/Darwin (PanVK uses DRM modifiers internally for AFBC/tiling)
    patch_file(
        MESA_SRC / "src/vulkan/runtime/vk_image.h",
        "#if DETECT_OS_LINUX || DETECT_OS_BSD\n   /* VK_EXT_drm_format_modifier",
        "#if DETECT_OS_LINUX || DETECT_OS_BSD || DETECT_OS_APPLE\n   /* VK_EXT_drm_format_modifier",
        "DETECT_OS_LINUX || DETECT_OS_BSD || DETECT_OS_APPLE",
    )
    vk_img_c = MESA_SRC / "src/vulkan/runtime/vk_image.c"
    txt_img_c = vk_img_c.read_text(encoding="utf-8")
    if "DETECT_OS_APPLE" not in txt_img_c:
        assert txt_img_c.count("#if DETECT_OS_LINUX || DETECT_OS_BSD") == 3
        vk_img_c.write_text(
            txt_img_c.replace("#if DETECT_OS_LINUX || DETECT_OS_BSD", "#if DETECT_OS_LINUX || DETECT_OS_BSD || DETECT_OS_APPLE"),
            encoding="utf-8",
        )
        print("  patched src/vulkan/runtime/vk_image.c", flush=True)

    # 18. src/util/cache_ops.h: disable EL0 cache ops on Darwin/XNU (SCTLR_EL1.UCT=0/UCI=0 traps mrs ctr_el0 & dc civac as SIGILL)
    patch_file(
        MESA_SRC / "src/util/cache_ops.h",
        "#if defined(_MSC_VER)\n   return false;\n#endif",
        "#if defined(_MSC_VER) || defined(__APPLE__)\n   /* XNU EL0 traps mrs ctr_el0 and dc cvac/civac as SIGILL; Darwin KMD uses WC BOs + EL1 BO_CPU_SYNC. */\n   return false;\n#endif",
        "defined(_MSC_VER) || defined(__APPLE__)",
    )

    # 19. src/util/cache_ops_aarch64.c: guard out mrs ctr_el0 and dc cvac/civac on __APPLE__
    patch_file(
        MESA_SRC / "src/util/cache_ops_aarch64.c",
        "static uint32_t\nget_ctr_el0(void)\n{\n   uint32_t ctr_el0;\n   __asm(\"mrs\\t%x0, ctr_el0\" : \"=r\"(ctr_el0));\n   return ctr_el0;\n}",
        "#ifdef __APPLE__\n"
        "static uint32_t\nget_ctr_el0(void)\n{\n   /* Safe 64-byte DminLine/CWG fallback without trapping EL0 mrs ctr_el0 on XNU. */\n   return (4u << 24) | (4u << 16);\n}\n"
        "#else\n"
        "static uint32_t\nget_ctr_el0(void)\n{\n   uint32_t ctr_el0;\n   __asm(\"mrs\\t%x0, ctr_el0\" : \"=r\"(ctr_el0));\n   return ctr_el0;\n}\n"
        "#endif",
        "Safe 64-byte DminLine/CWG fallback",
    )
    patch_file(
        MESA_SRC / "src/util/cache_ops_aarch64.c",
        "static void\nflush_l1_cacheline(UNUSED void *p)\n{\n   /* Clean data cache. */\n   __asm volatile(\"dc cvac, %0\" : : \"r\" (p) : \"memory\");\n}\n\nstatic void\nflush_inval_l1_cacheline(UNUSED void *p)\n{\n   /* Clean and Invalidate data cache, there is no separate Invalidate. */\n   __asm volatile(\"dc civac, %0\" : : \"r\" (p) : \"memory\");\n}",
        "static void\nflush_l1_cacheline(UNUSED void *p)\n{\n#ifdef __APPLE__\n   /* Never emit EL0 dc cvac on XNU; kernel EL1 handles WB sync via BO_CPU_SYNC. */\n   (void)p;\n#else\n   /* Clean data cache. */\n   __asm volatile(\"dc cvac, %0\" : : \"r\" (p) : \"memory\");\n#endif\n}\n\nstatic void\nflush_inval_l1_cacheline(UNUSED void *p)\n{\n#ifdef __APPLE__\n   /* Never emit EL0 dc civac on XNU; kernel EL1 handles WB sync via BO_CPU_SYNC. */\n   (void)p;\n#else\n   /* Clean and Invalidate data cache, there is no separate Invalidate. */\n   __asm volatile(\"dc civac, %0\" : : \"r\" (p) : \"memory\");\n#endif\n}",
        "Never emit EL0 dc cvac on XNU",
    )

    # 20. panvk_vX_physical_device.c: expose native PAN_ARCH >= 13 vertexPipelineStoresAndAtomics
    #     even when Mesa is built with -Dxmlconfig=disabled (drirc default is false without xmlconfig).
    patch_file(
        MESA_SRC / "src/panfrost/vulkan/panvk_vX_physical_device.c",
        "      .vertexPipelineStoresAndAtomics =\n"
        "         (PAN_ARCH >= 13 && instance->drirc.misc.enable_vertex_pipeline_stores_atomics) ||\n"
        "         instance->drirc.misc.force_enable_shader_atomics,",
        "      .vertexPipelineStoresAndAtomics =\n"
        "         (PAN_ARCH >= 13) ||\n"
        "         instance->drirc.misc.force_enable_shader_atomics,",
        ".vertexPipelineStoresAndAtomics =\n         (PAN_ARCH >= 13) ||",
    )

    # 21. bifrost_nir.c: fix bifrost_make_unified_idvs_shader() traversing only the first
    #     nir_block of each output branch instead of the entire nir_if subtree. Any VS with
    #     an early `if` (e.g. metal2vulkan bounds/null guard) left load_shader_output_pan
    #     unspecialized, tripling the shader and leaving live STORE.i16 psiz writes in
    #     all_triangles (which corrupts MALI_FIFO_FORMAT_BASIC position FIFO).
    patch_file(
        MESA_SRC / "src/panfrost/compiler/bifrost/bifrost_nir.c",
        "   nir_block *out_blocks[VA_SHADER_OUTPUT_COUNT] = {NULL};\n\n"
        "   for (enum va_shader_output out = 0; out < VA_SHADER_OUTPUT_COUNT; ++out) {\n"
        "      nir_def *cond =\n"
        "         nir_i2b(b, nir_iand_imm(b, shader_output, BITFIELD_BIT(out)));\n"
        "      nir_if *nif = nir_push_if(b, cond);\n"
        "      nir_cf_list_clone_and_reinsert(&old_blocks, &nif->cf_node, b->cursor,\n"
        "                                     NULL);\n"
        "      nir_pop_if(b, NULL);\n\n"
        "      out_blocks[out] = nir_if_first_then_block(nif);\n"
        "   }\n\n"
        "   /* After messing around with the CFG, reindex blocks. */\n"
        "   nir_index_blocks(impl);\n\n"
        "   /* This is more or less what nir_inline_sysval does, except that it uses a\n"
        "    * different constant depending on which of the out_blocks the intrinsic\n"
        "    * instruction is in.\n"
        "    */\n"
        "   for (enum va_shader_output out = 0; out < VA_SHADER_OUTPUT_COUNT; ++out) {\n"
        "      nir_block *out_block = out_blocks[out];\n"
        "      assert(out_block);\n\n"
        "      nir_foreach_block_in_cf_node_safe(block, &out_block->cf_node) {",
        "   nir_if *out_ifs[VA_SHADER_OUTPUT_COUNT] = {NULL};\n\n"
        "   for (enum va_shader_output out = 0; out < VA_SHADER_OUTPUT_COUNT; ++out) {\n"
        "      nir_def *cond =\n"
        "         nir_i2b(b, nir_iand_imm(b, shader_output, BITFIELD_BIT(out)));\n"
        "      nir_if *nif = nir_push_if(b, cond);\n"
        "      nir_cf_list_clone_and_reinsert(&old_blocks, &nif->cf_node, b->cursor,\n"
        "                                     NULL);\n"
        "      nir_pop_if(b, NULL);\n\n"
        "      out_ifs[out] = nif;\n"
        "   }\n\n"
        "   /* After messing around with the CFG, reindex blocks. */\n"
        "   nir_index_blocks(impl);\n\n"
        "   /* This is more or less what nir_inline_sysval does, except that it uses a\n"
        "    * different constant depending on which of the out_ifs the intrinsic\n"
        "    * instruction is in.\n"
        "    */\n"
        "   for (enum va_shader_output out = 0; out < VA_SHADER_OUTPUT_COUNT; ++out) {\n"
        "      nir_if *nif = out_ifs[out];\n"
        "      assert(nif);\n\n"
        "      nir_foreach_block_in_cf_node_safe(block, &nif->cf_node) {",
        "nir_if *out_ifs[VA_SHADER_OUTPUT_COUNT]",
    )

    # Export reproducible patch file for git tracking
    PATCH_EXPORT.parent.mkdir(parents=True, exist_ok=True)
    diff = subprocess.check_output(["git", "-C", str(MESA_SRC), "diff", "HEAD"], text=True)
    PATCH_EXPORT.write_text(diff, encoding="utf-8")
    print(f"Exported Mesa hook diff -> {PATCH_EXPORT} ({len(diff)} B)", flush=True)


def stage_host_tools():
    HOST_BIN.mkdir(parents=True, exist_ok=True)
    for rel, name in (
        ("src/compiler/clc/mesa_clc", "mesa_clc"),
        ("src/compiler/spirv/vtn_bindgen2", "vtn_bindgen2"),
        ("src/panfrost/clc/panfrost_compile", "panfrost_compile"),
    ):
        src = HOST_TOOLS_BUILD / rel
        assert src.is_file(), f"Missing host CLC tool: {src}"
        dst = HOST_BIN / name
        shutil.copy2(src, dst)
        dst.chmod(0o755)
    print(f"Staged host CLC tools in {HOST_BIN}", flush=True)


def ensure_panvk_sdk_stubs(s8f, env: dict):
    """Ensure libz.1.dylib + libz/libm/libdl/libpthread symlinks exist in the arm64e stub SDK."""
    s8f.ensure_arm64e_stub_sdk()
    usr_lib = SDK / "usr/lib"
    sys_stub = usr_lib / "libSystem.B.dylib"
    assert sys_stub.is_file(), f"Missing {sys_stub}"
    for alias in ("libm.dylib", "libdl.dylib", "libpthread.dylib"):
        p = usr_lib / alias
        if not p.exists():
            p.symlink_to("libSystem.B.dylib")

    libz_out = usr_lib / "libz.1.dylib"
    if not libz_out.is_file():
        tbd = usr_lib / "libz.1.tbd"
        assert tbd.is_file(), f"Missing {tbd}"
        install_name, compat, current, syms = s8f.parse_tbd_arm64e_exports(tbd)
        with tempfile.TemporaryDirectory(prefix="panvk-zlib-stub-", dir=OUT_DIR) as td:
            w = Path(td)
            lines = [".text"]
            for s in syms:
                q = s.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(".p2align 2")
                lines.append(f'.globl "{q}"')
                lines.append(f'"{q}":')
                lines.append("  ret")
            sp = w / "libz.s"
            op = w / "libz.o"
            sp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            subprocess.run([str(LLVM_BIN / "clang"), "-target", "arm64e-apple-ios27.0", "-c", str(sp), "-o", str(op)], env=env, check=True)
            subprocess.run([
                str(CLT_BIN / "ld"), "-dynamic", "-dylib", "-arch", "arm64e",
                "-platform_version", "ios", "27.0", "16.5",
                "-install_name", install_name,
                "-compatibility_version", compat,
                "-current_version", current,
                str(op), str(sys_stub), "-o", str(libz_out),
            ], env=env, check=True)
        print(f"Generated arm64e Mach-O stub: {libz_out.name} ({len(syms)} syms)", flush=True)
    libz_link = usr_lib / "libz.dylib"
    if not libz_link.exists():
        libz_link.symlink_to("libz.1.dylib")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reconfigure", action="store_true")
    parser.add_argument("--patch-only", action="store_true")
    args = parser.parse_args()

    apply_mesa_darwin_hooks()
    if args.patch_only:
        print("PANVK_PATCH_ONLY_DONE=1")
        return

    stage_host_tools()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Ensure arm64e SDK stubs exist (reuse Stage-8F's ensure_arm64e_stub_sdk + libz/libm/libdl)
    sys.path.insert(0, str(VIOLIN / "scripts/stage8f"))
    import build_appsync_and_trollstore as s8f
    stub_env = dict(os.environ)
    stub_env["PATH"] = f"{CLT_BIN}:{LLVM_BIN}:/usr/bin:/bin"
    stub_env["LC_ALL"] = "C"
    ensure_panvk_sdk_stubs(s8f, stub_env)

    clang = str(LLVM_BIN / "clang")
    clangxx = str(LLVM_BIN / "clang++")
    ar = next(p for p in [str(LLVM_BIN / "llvm-ar"), "/usr/bin/llvm-ar"] if Path(p).is_file())
    strip = str(CLT_BIN / "strip") if (CLT_BIN / "strip").is_file() else "/usr/bin/llvm-strip"
    assert Path(clang).is_file() and Path(clangxx).is_file() and SDK.is_dir()

    # Create thin clang wrappers so Meson cross-build always links with CLT ld64 + arm64e iOS 27.0 SDK
    wrap_dir = OUT_DIR / "wrappers"
    wrap_dir.mkdir(parents=True, exist_ok=True)
    for wname, real in (("arm64e-clang", clang), ("arm64e-clang++", clangxx)):
        wp = wrap_dir / wname
        wp.write_text(
            "#!/bin/sh\n"
            f'export PATH="{CLT_BIN}:{LLVM_BIN}:/usr/bin:/bin"\n'
            f'exec "{real}" -target arm64e-apple-ios27.0 -isysroot "{SDK}" '
            f'-B"{CLT_BIN}" -fstack-protector-strong "$@"\n'
        )
        wp.chmod(0o755)

    cross = OUT_DIR / "mesa-panvk-ios27.cross"
    cross.write_text(
        "[binaries]\n"
        f"c = {str(wrap_dir / 'arm64e-clang')!r}\n"
        f"cpp = {str(wrap_dir / 'arm64e-clang++')!r}\n"
        f"objc = {str(wrap_dir / 'arm64e-clang')!r}\n"
        f"ar = {ar!r}\n"
        f"strip = {strip!r}\n"
        "pkg-config = '/usr/bin/false'\n"
        "[host_machine]\n"
        "system = 'darwin'\n"
        "cpu_family = 'aarch64'\n"
        "cpu = 'arm64'\n"
        "endian = 'little'\n"
        "[properties]\n"
        "needs_exe_wrapper = true\n"
        "[built-in options]\n"
        "c_args = ['-D_DARWIN_C_SOURCE', '-Wno-deprecated-declarations']\n"
        "cpp_args = ['-D_DARWIN_C_SOURCE', '-Wno-deprecated-declarations']\n"
        "c_link_args = ['-Wl,-ios_version_min,27.0', '-Wl,-fixup_chains']\n"
        "cpp_link_args = ['-Wl,-ios_version_min,27.0', '-Wl,-fixup_chains']\n"
    )

    env = dict(os.environ)
    env["PATH"] = f"{HOST_BIN}:{CLT_BIN}:{LLVM_BIN}:/usr/bin:/bin"
    env["LC_ALL"] = "C"

    options = [
        "-Dgallium-drivers=",
        "-Dvulkan-drivers=panfrost",
        "-Dpanfrost-rust=false",
        f"-Dpan-darwin-abi-dir={ABI_DIR}",
        "-Dmesa-clc=system",
        "-Dprecomp-compiler=system",
        "-Dplatforms=",
        "-Dglx=disabled",
        "-Degl=disabled",
        "-Dgbm=disabled",
        "-Dopengl=false",
        "-Dgles1=disabled",
        "-Dgles2=disabled",
        "-Dllvm=disabled",
        "-Dxmlconfig=disabled",
        "-Dshader-cache=enabled",
        "-Dlibunwind=disabled",
        "-Dlmsensors=disabled",
        "-Dvalgrind=disabled",
        "-Dexpat=disabled",
        "-Dzstd=disabled",
        "-Dtools=",
        "-Dbuild-tests=false",
        "-Dvideo-codecs=",
        "-Dvulkan-layers=",
        "-Dbuildtype=release",
        "-Db_ndebug=true",
    ]

    if args.reconfigure or not (OUT_BUILD / "build.ninja").is_file():
        if OUT_BUILD.exists():
            shutil.rmtree(OUT_BUILD)
        cmd = ["meson", "setup", str(OUT_BUILD), str(MESA_SRC), "--wrap-mode=nodownload", "--cross-file", str(cross)] + options
    else:
        cmd = ["meson", "setup", "--reconfigure", str(OUT_BUILD), str(MESA_SRC), "--cross-file", str(cross)] + options

    cfg_log = OUT_DIR / "configure.log"
    print(f"+ {' '.join(cmd)} (log -> {cfg_log})", flush=True)
    with cfg_log.open("w") as lf:
        r = subprocess.run(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT)
    if r.returncode != 0:
        raise SystemExit(f"Meson configure failed:\n{cfg_log.read_text(errors='replace')[-4000:]}")

    build_log = OUT_DIR / "build.log"
    print(f"+ ninja -C {OUT_BUILD} -j12 src/panfrost/vulkan/libvulkan_panfrost.dylib (log -> {build_log})", flush=True)
    with build_log.open("w") as lf:
        r = subprocess.run(
            ["ninja", "-C", str(OUT_BUILD), "-j12", "src/panfrost/vulkan/libvulkan_panfrost.dylib"],
            env=env, stdout=lf, stderr=subprocess.STDOUT,
        )
    if r.returncode != 0:
        txt = build_log.read_text(errors="replace")
        errs = "\n".join(l for l in txt.splitlines() if ": error:" in l or "fatal error:" in l or "Undefined symbols" in l or l.startswith("FAILED:"))
        raise SystemExit(f"Ninja build failed:\n{errs[-4000:]}\n--- tail ---\n{txt[-2000:]}")

    built = OUT_BUILD / "src/panfrost/vulkan/libvulkan_panfrost.dylib"
    assert built.is_file(), f"Missing built dylib: {built}"
    final = OUT_DIR / "libvulkan_panfrost.dylib"
    shutil.copyfile(built, final)

    # Strip local symbols, self-bind weak Vulkan entrypoints, and 4K ad-hoc sign with ldid-host
    subprocess.run([str(CLT_BIN / "strip") if (CLT_BIN / "strip").is_file() else "/usr/bin/llvm-strip", "-x", str(final)], env=env, check=True)
    subprocess.run([sys.executable, "-B", str(UNIXNU / "scripts/macho-self-bind-weak-imports.py"), str(final)], env=env, check=True)

    # Set clean install_name and verify exports + zero non-weak flat undefined symbols
    nm = next(p for p in [str(LLVM_BIN / "llvm-nm"), "/usr/bin/llvm-nm"] if Path(p).is_file())
    syms = subprocess.check_output([nm, "-gU", str(final)], text=True)
    assert " T _vkGetInstanceProcAddr" in syms, "Missing _vkGetInstanceProcAddr export!"
    assert " T _vk_icdGetInstanceProcAddr" in syms, "Missing _vk_icdGetInstanceProcAddr export!"
    undef_lines = subprocess.check_output([nm, "-u", "-m", str(final)], text=True).splitlines()
    bad_undef = [l for l in undef_lines if "dynamically looked up" in l and "weak" not in l]
    assert not bad_undef, f"Non-weak flat-namespace undefined symbols in libvulkan_panfrost.dylib:\n" + "\n".join(bad_undef[:20])

    # Verify ZERO EL0-trapped AArch64 instructions (mrs ctr_el0, dc cvac/civac, ic ivau) exist in final dylib
    objdump = next((p for p in [str(LLVM_BIN / "llvm-objdump"), "/usr/bin/llvm-objdump"] if Path(p).is_file()), None)
    if objdump:
        dis = subprocess.check_output([objdump, "-d", str(final)], text=True)
        bad_insns = [
            l.strip() for l in dis.splitlines()
            if re.search(r"\b(?:mrs\s+\w+,\s*CTR_EL0|dc\s+(?:cvac|civac|ivac|cvau)|ic\s+ivau)\b", l, re.IGNORECASE)
        ]
        assert not bad_insns, "EL0-trapped AArch64 instructions found in libvulkan_panfrost.dylib:\n" + "\n".join(bad_insns[:20])
        print("  verified 0 EL0-trapped instructions (CTR_EL0 / dc cvac / dc civac)", flush=True)

    # Verify arm64e Mach-O header & extract LC_UUID
    raw_bin = final.read_bytes()
    magic, cputype, subtype = int.from_bytes(raw_bin[0:4], "little"), int.from_bytes(raw_bin[4:8], "little"), int.from_bytes(raw_bin[8:12], "little")
    assert (magic, cputype, subtype & 0xFFFFFF) == (0xFEEDFACF, 0x100000C, 2), f"Expected arm64e Mach-O, got {(hex(magic), hex(cputype), hex(subtype))}"

    # Extract LC_UUID (cmd == 0x1B)
    import struct
    ncmds = struct.unpack_from("<I", raw_bin, 16)[0]
    pos = 32
    uuid_hex = None
    for _ in range(ncmds):
        cmd, cmdsz = struct.unpack_from("<II", raw_bin, pos)
        if cmd == 0x1B:
            uuid_hex = raw_bin[pos + 8 : pos + 24].hex()
            break
        pos += cmdsz
    assert uuid_hex, "libvulkan_panfrost.dylib missing LC_UUID!"

    # 4 KiB ad-hoc sign with empty requirements (matching Stage-8F & Apple codesign)
    assert LDID_HOST.is_file(), f"Missing host ldid: {LDID_HOST}"
    req_file = OUT_DIR / "empty.req"
    req_file.write_bytes(bytes.fromhex("fade0c010000000c00000000"))
    subprocess.run([str(LDID_HOST), "-Hsha256", f"-Q{req_file}", "-Iorg.unixnu.panvk", "-S", str(final)], check=True)
    cs = s8f.parse_macho_codesig(final, verify_pages=True)
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    info = {
        "dylib": str(final),
        "bytes": final.stat().st_size,
        "sha256": digest,
        "uuid": uuid_hex,
        "cdhash": cs["cdhash"],
        "identifier": cs["identifier"],
        "page_size": cs["page_size"],
    }
    (OUT_DIR / "panvk-build-info.json").write_text(json.dumps(info, indent=2) + "\n")
    print(f"PASS: libvulkan_panfrost.dylib ({final.stat().st_size} B, uuid={uuid_hex}, cdhash={cs['cdhash']})", flush=True)


if __name__ == "__main__":
    main()
