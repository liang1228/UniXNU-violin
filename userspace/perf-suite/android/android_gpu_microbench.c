/* SPDX-License-Identifier: MIT */
/* android_gpu_microbench.c — Android 17 AArch64 Vulkan 1.1+ compute GPU microbenchmark
 * apples-to-apples with iPadOS violin_gpu_microbench.mm (7 identical kernels & sizes).
 *
 * Uses VK_NO_PROTOTYPES + runtime dlopen("libvulkan.so") (fallback "libvulkan.so.1" on Linux host)
 * so the exact same C11 source builds both:
 *   1) Android 17 AArch64 Bionic PIE binary (PT_INTERP=/system/bin/linker64, zero NDK required)
 *   2) x86_64 Linux host TDD binary tested live against Mesa Lavapipe Vulkan 1.4!
 */
#include "android_bionic_abi.h"

#define VK_NO_PROTOTYPES 1
#include <vulkan/vulkan_core.h>

#include "../ViolinGpuBenchCore.h"
#include "android_gpu_shaders_spv.h"

/* ---------- Minimal FD-based I/O (zero FILE* stdout/stderr ABI dependency) ---------- */

static void write_all(int fd, const char *buf, size_t len) {
    size_t off = 0u;
    while (off < len) {
        ssize_t n = write(fd, buf + off, len - off);
        if (n <= 0) {
            break;
        }
        off += (size_t)n;
    }
}

static void fd_vprintf(int fd, const char *fmt, va_list ap) {
    char buf[1024];
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    if (n <= 0) {
        return;
    }
    size_t len = ((size_t)n < sizeof(buf)) ? (size_t)n : (sizeof(buf) - 1u);
    write_all(fd, buf, len);
}

static void out_printf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void out_printf(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fd_vprintf(1, fmt, ap);
    va_end(ap);
}

static void err_printf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void err_printf(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fd_vprintf(2, fmt, ap);
    va_end(ap);
}

static inline double my_fabs(double x) {
    return (x < 0.0) ? -x : x;
}

static double now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &ts) != 0) {
        clock_gettime(CLOCK_MONOTONIC, &ts);
    }
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec * 1e-6;
}

/* ---------- Metric Collector ---------- */

typedef struct {
    char key[64];
    double value;
    char unit[24];
    char detail[192];
} vk_metric_t;

#define MAX_VK_METRICS 32

typedef struct {
    vk_metric_t items[MAX_VK_METRICS];
    size_t count;
    int json_mode;
} vk_result_set_t;

static void record_metric(vk_result_set_t *rs, const char *key, double val, const char *unit, const char *detail) {
    if (rs->count < MAX_VK_METRICS) {
        vk_metric_t *m = &rs->items[rs->count++];
        snprintf(m->key, sizeof(m->key), "%s", key);
        m->value = val;
        snprintf(m->unit, sizeof(m->unit), "%s", unit);
        snprintf(m->detail, sizeof(m->detail), "%s", detail ? detail : "");
    }
    if (!rs->json_mode) {
        if (detail && detail[0] != '\0') {
            out_printf("%s: %.2f %s (%s)\n", key, val, unit, detail);
        } else {
            out_printf("%s: %.2f %s\n", key, val, unit);
        }
    }
}

static void emit_error(int json_mode, const char *msg) {
    if (json_mode) {
        out_printf("{\"tool\":\"android_gpu_microbench\",\"ok\":false,\"error\":\"%s\"}\n", msg);
    } else {
        err_printf("ERROR: %s\n", msg);
    }
}

/* ---------- Dynamic Vulkan Function Table ---------- */

typedef struct {
    void *so_handle;
    PFN_vkGetInstanceProcAddr vkGetInstanceProcAddr;
    PFN_vkCreateInstance vkCreateInstance;
    PFN_vkDestroyInstance vkDestroyInstance;
    PFN_vkEnumerateInstanceVersion vkEnumerateInstanceVersion;
    PFN_vkEnumeratePhysicalDevices vkEnumeratePhysicalDevices;
    PFN_vkGetPhysicalDeviceProperties vkGetPhysicalDeviceProperties;
    PFN_vkGetPhysicalDeviceMemoryProperties vkGetPhysicalDeviceMemoryProperties;
    PFN_vkGetPhysicalDeviceQueueFamilyProperties vkGetPhysicalDeviceQueueFamilyProperties;
    PFN_vkGetPhysicalDeviceFeatures2 vkGetPhysicalDeviceFeatures2;
    PFN_vkEnumerateDeviceExtensionProperties vkEnumerateDeviceExtensionProperties;
    PFN_vkCreateDevice vkCreateDevice;
    PFN_vkGetDeviceProcAddr vkGetDeviceProcAddr;

    /* Device-level functions */
    PFN_vkDestroyDevice vkDestroyDevice;
    PFN_vkGetDeviceQueue vkGetDeviceQueue;
    PFN_vkDeviceWaitIdle vkDeviceWaitIdle;
    PFN_vkCreateCommandPool vkCreateCommandPool;
    PFN_vkDestroyCommandPool vkDestroyCommandPool;
    PFN_vkAllocateCommandBuffers vkAllocateCommandBuffers;
    PFN_vkFreeCommandBuffers vkFreeCommandBuffers;
    PFN_vkResetCommandBuffer vkResetCommandBuffer;
    PFN_vkBeginCommandBuffer vkBeginCommandBuffer;
    PFN_vkEndCommandBuffer vkEndCommandBuffer;
    PFN_vkCreateFence vkCreateFence;
    PFN_vkDestroyFence vkDestroyFence;
    PFN_vkResetFences vkResetFences;
    PFN_vkWaitForFences vkWaitForFences;
    PFN_vkQueueSubmit vkQueueSubmit;
    PFN_vkCreateBuffer vkCreateBuffer;
    PFN_vkDestroyBuffer vkDestroyBuffer;
    PFN_vkGetBufferMemoryRequirements vkGetBufferMemoryRequirements;
    PFN_vkAllocateMemory vkAllocateMemory;
    PFN_vkFreeMemory vkFreeMemory;
    PFN_vkBindBufferMemory vkBindBufferMemory;
    PFN_vkMapMemory vkMapMemory;
    PFN_vkUnmapMemory vkUnmapMemory;
    PFN_vkCreateImage vkCreateImage;
    PFN_vkDestroyImage vkDestroyImage;
    PFN_vkGetImageMemoryRequirements vkGetImageMemoryRequirements;
    PFN_vkBindImageMemory vkBindImageMemory;
    PFN_vkCreateImageView vkCreateImageView;
    PFN_vkDestroyImageView vkDestroyImageView;
    PFN_vkCreateSampler vkCreateSampler;
    PFN_vkDestroySampler vkDestroySampler;
    PFN_vkCreateShaderModule vkCreateShaderModule;
    PFN_vkDestroyShaderModule vkDestroyShaderModule;
    PFN_vkCreateDescriptorSetLayout vkCreateDescriptorSetLayout;
    PFN_vkDestroyDescriptorSetLayout vkDestroyDescriptorSetLayout;
    PFN_vkCreateDescriptorPool vkCreateDescriptorPool;
    PFN_vkDestroyDescriptorPool vkDestroyDescriptorPool;
    PFN_vkAllocateDescriptorSets vkAllocateDescriptorSets;
    PFN_vkUpdateDescriptorSets vkUpdateDescriptorSets;
    PFN_vkCreatePipelineLayout vkCreatePipelineLayout;
    PFN_vkDestroyPipelineLayout vkDestroyPipelineLayout;
    PFN_vkCreateComputePipelines vkCreateComputePipelines;
    PFN_vkDestroyPipeline vkDestroyPipeline;
    PFN_vkCmdBindPipeline vkCmdBindPipeline;
    PFN_vkCmdBindDescriptorSets vkCmdBindDescriptorSets;
    PFN_vkCmdPushConstants vkCmdPushConstants;
    PFN_vkCmdDispatch vkCmdDispatch;
    PFN_vkCmdPipelineBarrier vkCmdPipelineBarrier;
    PFN_vkCmdClearColorImage vkCmdClearColorImage;

    VkInstance instance;
    VkPhysicalDevice phys;
    VkPhysicalDeviceProperties props;
    VkPhysicalDeviceMemoryProperties mem_props;
    VkDevice device;
    uint32_t queue_family;
    VkQueue queue;
    VkCommandPool cmd_pool;
    VkCommandBuffer cmd_buf;
    VkFence fence;
    int has_fp16_alu;
    int has_fp16_storage;
    int is_unified_mem;
} vk_ctx_t;

typedef struct {
    VkBuffer buf;
    VkDeviceMemory mem;
    VkDeviceSize size;
    void *mapped;
} vk_buf_t;

typedef struct {
    VkImage img;
    VkDeviceMemory mem;
    VkImageView view;
    uint32_t w;
    uint32_t h;
    VkImageLayout layout;
    int device_local;
} vk_img_t;

typedef struct {
    VkShaderModule mod;
    VkDescriptorSetLayout dsl;
    VkPipelineLayout pl;
    VkPipeline pipe;
} vk_pipe_t;

static int load_vk_global(vk_ctx_t *v) {
    v->so_handle = dlopen("libvulkan.so", RTLD_NOW | RTLD_LOCAL);
    if (!v->so_handle) {
        v->so_handle = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
    }
    if (!v->so_handle) {
        return -1;
    }
    v->vkGetInstanceProcAddr = (PFN_vkGetInstanceProcAddr)dlsym(v->so_handle, "vkGetInstanceProcAddr");
    if (!v->vkGetInstanceProcAddr) {
        return -1;
    }
    v->vkCreateInstance = (PFN_vkCreateInstance)v->vkGetInstanceProcAddr(VK_NULL_HANDLE, "vkCreateInstance");
    v->vkEnumerateInstanceVersion = (PFN_vkEnumerateInstanceVersion)v->vkGetInstanceProcAddr(VK_NULL_HANDLE, "vkEnumerateInstanceVersion");
    return v->vkCreateInstance ? 0 : -1;
}

#define LOAD_INST(V, NAME)                                                              \
    do {                                                                                \
        (V)->NAME = (PFN_##NAME)(V)->vkGetInstanceProcAddr((V)->instance, #NAME);       \
        if (!(V)->NAME) return -1;                                                      \
    } while (0)

#define LOAD_DEV(V, NAME)                                                               \
    do {                                                                                \
        (V)->NAME = (PFN_##NAME)(V)->vkGetDeviceProcAddr((V)->device, #NAME);           \
        if (!(V)->NAME) return -1;                                                      \
    } while (0)

static int init_vk_context(vk_ctx_t *v, char *err_buf, size_t err_cap) {
    memset(v, 0, sizeof(*v));
    if (load_vk_global(v) != 0) {
        const char *de = dlerror();
        snprintf(err_buf, err_cap, "Failed to load libvulkan.so: %s", de ? de : "unknown");
        return -1;
    }

    uint32_t api_ver = VK_API_VERSION_1_1;
    if (v->vkEnumerateInstanceVersion) {
        uint32_t inst_ver = 0;
        if (v->vkEnumerateInstanceVersion(&inst_ver) == VK_SUCCESS && inst_ver >= VK_API_VERSION_1_1) {
            api_ver = (inst_ver >= VK_API_VERSION_1_3) ? VK_API_VERSION_1_3 : inst_ver;
        }
    }

    VkApplicationInfo app;
    memset(&app, 0, sizeof(app));
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "android_gpu_microbench";
    app.applicationVersion = 1u;
    app.pEngineName = "unixnu-violin-perf-suite";
    app.engineVersion = 1u;
    app.apiVersion = api_ver;

    VkInstanceCreateInfo ici;
    memset(&ici, 0, sizeof(ici));
    ici.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    ici.pApplicationInfo = &app;

    VkResult vr = v->vkCreateInstance(&ici, NULL, &v->instance);
    if (vr != VK_SUCCESS) {
        snprintf(err_buf, err_cap, "vkCreateInstance failed (VkResult=%d)", (int)vr);
        return -1;
    }

    LOAD_INST(v, vkDestroyInstance);
    LOAD_INST(v, vkEnumeratePhysicalDevices);
    LOAD_INST(v, vkGetPhysicalDeviceProperties);
    LOAD_INST(v, vkGetPhysicalDeviceMemoryProperties);
    LOAD_INST(v, vkGetPhysicalDeviceQueueFamilyProperties);
    LOAD_INST(v, vkGetPhysicalDeviceFeatures2);
    LOAD_INST(v, vkEnumerateDeviceExtensionProperties);
    LOAD_INST(v, vkCreateDevice);
    LOAD_INST(v, vkGetDeviceProcAddr);

    uint32_t dev_cnt = 0;
    vr = v->vkEnumeratePhysicalDevices(v->instance, &dev_cnt, NULL);
    if (vr != VK_SUCCESS || dev_cnt == 0u) {
        snprintf(err_buf, err_cap, "No Vulkan physical devices found (rc=%d)", (int)vr);
        return -1;
    }
    if (dev_cnt > 16u) dev_cnt = 16u;
    VkPhysicalDevice devs[16];
    v->vkEnumeratePhysicalDevices(v->instance, &dev_cnt, devs);

    /* Prefer hardware GPU (integrated / discrete) over software CPU (Lavapipe) */
    int best_score = -1;
    uint32_t best_idx = 0u;
    for (uint32_t i = 0u; i < dev_cnt; ++i) {
        VkPhysicalDeviceProperties p;
        v->vkGetPhysicalDeviceProperties(devs[i], &p);
        int score = 1;
        if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU) score = 100;
        else if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU) score = 90;
        else if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU) score = 50;
        else if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_CPU) score = 10;
        if (score > best_score) {
            best_score = score;
            best_idx = i;
        }
    }
    v->phys = devs[best_idx];
    v->vkGetPhysicalDeviceProperties(v->phys, &v->props);
    v->vkGetPhysicalDeviceMemoryProperties(v->phys, &v->mem_props);

    /* Check unified memory (any heap/type with both DEVICE_LOCAL and HOST_VISIBLE) */
    v->is_unified_mem = 0;
    for (uint32_t i = 0u; i < v->mem_props.memoryTypeCount; ++i) {
        VkMemoryPropertyFlags f = v->mem_props.memoryTypes[i].propertyFlags;
        if ((f & (VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT | VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT)) ==
            (VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT | VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT)) {
            v->is_unified_mem = 1;
            break;
        }
    }

    /* Pick compute queue family */
    uint32_t qf_cnt = 0u;
    v->vkGetPhysicalDeviceQueueFamilyProperties(v->phys, &qf_cnt, NULL);
    if (qf_cnt == 0u) {
        snprintf(err_buf, err_cap, "Zero Vulkan queue families");
        return -1;
    }
    if (qf_cnt > 32u) qf_cnt = 32u;
    VkQueueFamilyProperties qfps[32];
    v->vkGetPhysicalDeviceQueueFamilyProperties(v->phys, &qf_cnt, qfps);
    uint32_t chosen_qf = 0xFFFFFFFFu;
    for (uint32_t i = 0u; i < qf_cnt; ++i) {
        if ((qfps[i].queueFlags & VK_QUEUE_COMPUTE_BIT) && qfps[i].queueCount > 0u) {
            chosen_qf = i;
            /* Prefer graphics+compute queue for broad driver compatibility (Mali/Lavapipe) */
            if (qfps[i].queueFlags & VK_QUEUE_GRAPHICS_BIT) {
                break;
            }
        }
    }
    if (chosen_qf == 0xFFFFFFFFu) {
        snprintf(err_buf, err_cap, "No compute-capable Vulkan queue family");
        return -1;
    }
    v->queue_family = chosen_qf;

    /* Probe FP16 ALU + 16-bit storage features (Vulkan 1.1+ core / KHR) */
    VkPhysicalDeviceShaderFloat16Int8Features f16_feat;
    memset(&f16_feat, 0, sizeof(f16_feat));
    f16_feat.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SHADER_FLOAT16_INT8_FEATURES;

    VkPhysicalDevice16BitStorageFeatures s16_feat;
    memset(&s16_feat, 0, sizeof(s16_feat));
    s16_feat.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_16BIT_STORAGE_FEATURES;
    s16_feat.pNext = &f16_feat;

    VkPhysicalDeviceFeatures2 feats2;
    memset(&feats2, 0, sizeof(feats2));
    feats2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2;
    feats2.pNext = &s16_feat;
    v->vkGetPhysicalDeviceFeatures2(v->phys, &feats2);

    v->has_fp16_alu = f16_feat.shaderFloat16 ? 1 : 0;
    v->has_fp16_storage = s16_feat.storageBuffer16BitAccess ? 1 : 0;

    /* Check device extensions for Vulkan 1.1 devices that still advertise KHR names */
    const char *enabled_exts[4];
    uint32_t enabled_ext_cnt = 0u;
    uint32_t ext_cnt = 0u;
    if (v->vkEnumerateDeviceExtensionProperties(v->phys, NULL, &ext_cnt, NULL) == VK_SUCCESS && ext_cnt > 0u) {
        VkExtensionProperties *exts = (VkExtensionProperties *)calloc(ext_cnt, sizeof(VkExtensionProperties));
        if (exts) {
            v->vkEnumerateDeviceExtensionProperties(v->phys, NULL, &ext_cnt, exts);
            int have_f16_ext = 0, have_s16_ext = 0;
            for (uint32_t i = 0u; i < ext_cnt; ++i) {
                if (strcmp(exts[i].extensionName, "VK_KHR_shader_float16_int8") == 0) have_f16_ext = 1;
                if (strcmp(exts[i].extensionName, "VK_KHR_16bit_storage") == 0) have_s16_ext = 1;
            }
            if (v->props.apiVersion < VK_API_VERSION_1_2) {
                if (v->has_fp16_alu && have_f16_ext) enabled_exts[enabled_ext_cnt++] = "VK_KHR_shader_float16_int8";
                if (v->has_fp16_storage && have_s16_ext) enabled_exts[enabled_ext_cnt++] = "VK_KHR_16bit_storage";
            }
            free(exts);
        }
    }

    VkPhysicalDeviceShaderFloat16Int8Features en_f16;
    memset(&en_f16, 0, sizeof(en_f16));
    en_f16.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_SHADER_FLOAT16_INT8_FEATURES;
    en_f16.shaderFloat16 = v->has_fp16_alu ? VK_TRUE : VK_FALSE;

    VkPhysicalDevice16BitStorageFeatures en_s16;
    memset(&en_s16, 0, sizeof(en_s16));
    en_s16.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_16BIT_STORAGE_FEATURES;
    en_s16.storageBuffer16BitAccess = v->has_fp16_storage ? VK_TRUE : VK_FALSE;

    void *dev_pnext = NULL;
    if (v->has_fp16_alu) {
        en_f16.pNext = dev_pnext;
        dev_pnext = &en_f16;
    }
    if (v->has_fp16_storage) {
        en_s16.pNext = dev_pnext;
        dev_pnext = &en_s16;
    }

    float qprio = 1.0f;
    VkDeviceQueueCreateInfo qci;
    memset(&qci, 0, sizeof(qci));
    qci.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
    qci.queueFamilyIndex = v->queue_family;
    qci.queueCount = 1u;
    qci.pQueuePriorities = &qprio;

    VkDeviceCreateInfo dci;
    memset(&dci, 0, sizeof(dci));
    dci.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
    dci.pNext = dev_pnext;
    dci.queueCreateInfoCount = 1u;
    dci.pQueueCreateInfos = &qci;
    dci.enabledExtensionCount = enabled_ext_cnt;
    dci.ppEnabledExtensionNames = enabled_ext_cnt ? enabled_exts : NULL;

    vr = v->vkCreateDevice(v->phys, &dci, NULL, &v->device);
    if (vr != VK_SUCCESS) {
        /* Fallback without FP16 pNext in case a quirky driver rejects it */
        v->has_fp16_alu = 0;
        v->has_fp16_storage = 0;
        dci.pNext = NULL;
        dci.enabledExtensionCount = 0u;
        dci.ppEnabledExtensionNames = NULL;
        vr = v->vkCreateDevice(v->phys, &dci, NULL, &v->device);
        if (vr != VK_SUCCESS) {
            snprintf(err_buf, err_cap, "vkCreateDevice failed (VkResult=%d)", (int)vr);
            return -1;
        }
    }

    LOAD_DEV(v, vkDestroyDevice);
    LOAD_DEV(v, vkGetDeviceQueue);
    LOAD_DEV(v, vkDeviceWaitIdle);
    LOAD_DEV(v, vkCreateCommandPool);
    LOAD_DEV(v, vkDestroyCommandPool);
    LOAD_DEV(v, vkAllocateCommandBuffers);
    LOAD_DEV(v, vkFreeCommandBuffers);
    LOAD_DEV(v, vkResetCommandBuffer);
    LOAD_DEV(v, vkBeginCommandBuffer);
    LOAD_DEV(v, vkEndCommandBuffer);
    LOAD_DEV(v, vkCreateFence);
    LOAD_DEV(v, vkDestroyFence);
    LOAD_DEV(v, vkResetFences);
    LOAD_DEV(v, vkWaitForFences);
    LOAD_DEV(v, vkQueueSubmit);
    LOAD_DEV(v, vkCreateBuffer);
    LOAD_DEV(v, vkDestroyBuffer);
    LOAD_DEV(v, vkGetBufferMemoryRequirements);
    LOAD_DEV(v, vkAllocateMemory);
    LOAD_DEV(v, vkFreeMemory);
    LOAD_DEV(v, vkBindBufferMemory);
    LOAD_DEV(v, vkMapMemory);
    LOAD_DEV(v, vkUnmapMemory);
    LOAD_DEV(v, vkCreateImage);
    LOAD_DEV(v, vkDestroyImage);
    LOAD_DEV(v, vkGetImageMemoryRequirements);
    LOAD_DEV(v, vkBindImageMemory);
    LOAD_DEV(v, vkCreateImageView);
    LOAD_DEV(v, vkDestroyImageView);
    LOAD_DEV(v, vkCreateSampler);
    LOAD_DEV(v, vkDestroySampler);
    LOAD_DEV(v, vkCreateShaderModule);
    LOAD_DEV(v, vkDestroyShaderModule);
    LOAD_DEV(v, vkCreateDescriptorSetLayout);
    LOAD_DEV(v, vkDestroyDescriptorSetLayout);
    LOAD_DEV(v, vkCreateDescriptorPool);
    LOAD_DEV(v, vkDestroyDescriptorPool);
    LOAD_DEV(v, vkAllocateDescriptorSets);
    LOAD_DEV(v, vkUpdateDescriptorSets);
    LOAD_DEV(v, vkCreatePipelineLayout);
    LOAD_DEV(v, vkDestroyPipelineLayout);
    LOAD_DEV(v, vkCreateComputePipelines);
    LOAD_DEV(v, vkDestroyPipeline);
    LOAD_DEV(v, vkCmdBindPipeline);
    LOAD_DEV(v, vkCmdBindDescriptorSets);
    LOAD_DEV(v, vkCmdPushConstants);
    LOAD_DEV(v, vkCmdDispatch);
    LOAD_DEV(v, vkCmdPipelineBarrier);
    LOAD_DEV(v, vkCmdClearColorImage);

    v->vkGetDeviceQueue(v->device, v->queue_family, 0u, &v->queue);

    VkCommandPoolCreateInfo cpci;
    memset(&cpci, 0, sizeof(cpci));
    cpci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    cpci.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    cpci.queueFamilyIndex = v->queue_family;
    if (v->vkCreateCommandPool(v->device, &cpci, NULL, &v->cmd_pool) != VK_SUCCESS) {
        snprintf(err_buf, err_cap, "vkCreateCommandPool failed");
        return -1;
    }

    VkCommandBufferAllocateInfo cbai;
    memset(&cbai, 0, sizeof(cbai));
    cbai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cbai.commandPool = v->cmd_pool;
    cbai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbai.commandBufferCount = 1u;
    if (v->vkAllocateCommandBuffers(v->device, &cbai, &v->cmd_buf) != VK_SUCCESS) {
        snprintf(err_buf, err_cap, "vkAllocateCommandBuffers failed");
        return -1;
    }

    VkFenceCreateInfo fci;
    memset(&fci, 0, sizeof(fci));
    fci.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
    if (v->vkCreateFence(v->device, &fci, NULL, &v->fence) != VK_SUCCESS) {
        snprintf(err_buf, err_cap, "vkCreateFence failed");
        return -1;
    }
    return 0;
}

static void destroy_vk_context(vk_ctx_t *v) {
    if (v->device) {
        v->vkDeviceWaitIdle(v->device);
        if (v->fence) v->vkDestroyFence(v->device, v->fence, NULL);
        if (v->cmd_buf) v->vkFreeCommandBuffers(v->device, v->cmd_pool, 1u, &v->cmd_buf);
        if (v->cmd_pool) v->vkDestroyCommandPool(v->device, v->cmd_pool, NULL);
        v->vkDestroyDevice(v->device, NULL);
    }
    if (v->instance) {
        v->vkDestroyInstance(v->instance, NULL);
    }
    if (v->so_handle) {
        dlclose(v->so_handle);
    }
}

/* ---------- Memory, Buffer, Image, and Compute Pipeline Helpers ---------- */

static uint32_t find_mem_type(const vk_ctx_t *v, uint32_t type_bits,
                              VkMemoryPropertyFlags pref, VkMemoryPropertyFlags req) {
    for (uint32_t i = 0u; i < v->mem_props.memoryTypeCount; ++i) {
        if ((type_bits & (1u << i)) && ((v->mem_props.memoryTypes[i].propertyFlags & pref) == pref)) {
            return i;
        }
    }
    for (uint32_t i = 0u; i < v->mem_props.memoryTypeCount; ++i) {
        if ((type_bits & (1u << i)) && ((v->mem_props.memoryTypes[i].propertyFlags & req) == req)) {
            return i;
        }
    }
    return 0xFFFFFFFFu;
}

static int create_shared_buf(vk_ctx_t *v, VkDeviceSize size, vk_buf_t *out) {
    memset(out, 0, sizeof(*out));
    out->size = size;

    VkBufferCreateInfo bci;
    memset(&bci, 0, sizeof(bci));
    bci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    bci.size = size;
    bci.usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    if (v->vkCreateBuffer(v->device, &bci, NULL, &out->buf) != VK_SUCCESS) {
        return -1;
    }

    VkMemoryRequirements mr;
    v->vkGetBufferMemoryRequirements(v->device, out->buf, &mr);
    VkMemoryPropertyFlags req = VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    VkMemoryPropertyFlags pref = req | VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT;
    uint32_t mt = find_mem_type(v, mr.memoryTypeBits, pref, req);
    if (mt == 0xFFFFFFFFu) {
        v->vkDestroyBuffer(v->device, out->buf, NULL);
        out->buf = VK_NULL_HANDLE;
        return -1;
    }

    VkMemoryAllocateInfo mai;
    memset(&mai, 0, sizeof(mai));
    mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
    mai.allocationSize = mr.size;
    mai.memoryTypeIndex = mt;
    if (v->vkAllocateMemory(v->device, &mai, NULL, &out->mem) != VK_SUCCESS) {
        v->vkDestroyBuffer(v->device, out->buf, NULL);
        out->buf = VK_NULL_HANDLE;
        return -1;
    }
    if (v->vkBindBufferMemory(v->device, out->buf, out->mem, 0u) != VK_SUCCESS ||
        v->vkMapMemory(v->device, out->mem, 0u, size, 0u, &out->mapped) != VK_SUCCESS) {
        v->vkFreeMemory(v->device, out->mem, NULL);
        v->vkDestroyBuffer(v->device, out->buf, NULL);
        memset(out, 0, sizeof(*out));
        return -1;
    }
    return 0;
}

static void destroy_buf(vk_ctx_t *v, vk_buf_t *b) {
    if (b->mapped && b->mem) v->vkUnmapMemory(v->device, b->mem);
    if (b->buf) v->vkDestroyBuffer(v->device, b->buf, NULL);
    if (b->mem) v->vkFreeMemory(v->device, b->mem, NULL);
    memset(b, 0, sizeof(*b));
}

static int create_blur_img(vk_ctx_t *v, uint32_t w, uint32_t h, vk_img_t *out) {
    memset(out, 0, sizeof(*out));
    out->w = w;
    out->h = h;
    out->layout = VK_IMAGE_LAYOUT_UNDEFINED;

    VkImageCreateInfo ici;
    memset(&ici, 0, sizeof(ici));
    ici.sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO;
    ici.imageType = VK_IMAGE_TYPE_2D;
    ici.format = VK_FORMAT_R8G8B8A8_UNORM;
    ici.extent.width = w;
    ici.extent.height = h;
    ici.extent.depth = 1u;
    ici.mipLevels = 1u;
    ici.arrayLayers = 1u;
    ici.samples = VK_SAMPLE_COUNT_1_BIT;
    ici.tiling = VK_IMAGE_TILING_OPTIMAL;
    ici.usage = VK_IMAGE_USAGE_SAMPLED_BIT | VK_IMAGE_USAGE_STORAGE_BIT | VK_IMAGE_USAGE_TRANSFER_DST_BIT;
    ici.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    ici.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
    if (v->vkCreateImage(v->device, &ici, NULL, &out->img) != VK_SUCCESS) {
        return -1;
    }

    VkMemoryRequirements mr;
    v->vkGetImageMemoryRequirements(v->device, out->img, &mr);
    uint32_t mt = find_mem_type(v, mr.memoryTypeBits, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT, 0u);
    if (mt == 0xFFFFFFFFu) {
        v->vkDestroyImage(v->device, out->img, NULL);
        out->img = VK_NULL_HANDLE;
        return -1;
    }
    out->device_local = (v->mem_props.memoryTypes[mt].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT) ? 1 : 0;

    VkMemoryAllocateInfo mai;
    memset(&mai, 0, sizeof(mai));
    mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
    mai.allocationSize = mr.size;
    mai.memoryTypeIndex = mt;
    if (v->vkAllocateMemory(v->device, &mai, NULL, &out->mem) != VK_SUCCESS ||
        v->vkBindImageMemory(v->device, out->img, out->mem, 0u) != VK_SUCCESS) {
        if (out->mem) v->vkFreeMemory(v->device, out->mem, NULL);
        v->vkDestroyImage(v->device, out->img, NULL);
        memset(out, 0, sizeof(*out));
        return -1;
    }

    VkImageViewCreateInfo ivci;
    memset(&ivci, 0, sizeof(ivci));
    ivci.sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO;
    ivci.image = out->img;
    ivci.viewType = VK_IMAGE_VIEW_TYPE_2D;
    ivci.format = VK_FORMAT_R8G8B8A8_UNORM;
    ivci.subresourceRange.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
    ivci.subresourceRange.levelCount = 1u;
    ivci.subresourceRange.layerCount = 1u;
    if (v->vkCreateImageView(v->device, &ivci, NULL, &out->view) != VK_SUCCESS) {
        v->vkFreeMemory(v->device, out->mem, NULL);
        v->vkDestroyImage(v->device, out->img, NULL);
        memset(out, 0, sizeof(*out));
        return -1;
    }
    return 0;
}

static void destroy_img(vk_ctx_t *v, vk_img_t *im) {
    if (im->view) v->vkDestroyImageView(v->device, im->view, NULL);
    if (im->img) v->vkDestroyImage(v->device, im->img, NULL);
    if (im->mem) v->vkFreeMemory(v->device, im->mem, NULL);
    memset(im, 0, sizeof(*im));
}

static int create_compute_pipe(vk_ctx_t *v,
                               const uint32_t *spv_words, size_t spv_bytes,
                               const VkDescriptorSetLayoutBinding *bindings, uint32_t binding_cnt,
                               uint32_t push_const_bytes,
                               vk_pipe_t *out) {
    memset(out, 0, sizeof(*out));

    VkShaderModuleCreateInfo smci;
    memset(&smci, 0, sizeof(smci));
    smci.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
    smci.codeSize = spv_bytes;
    smci.pCode = spv_words;
    if (v->vkCreateShaderModule(v->device, &smci, NULL, &out->mod) != VK_SUCCESS) {
        return -1;
    }

    VkDescriptorSetLayoutCreateInfo dslci;
    memset(&dslci, 0, sizeof(dslci));
    dslci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO;
    dslci.bindingCount = binding_cnt;
    dslci.pBindings = bindings;
    if (v->vkCreateDescriptorSetLayout(v->device, &dslci, NULL, &out->dsl) != VK_SUCCESS) {
        return -1;
    }

    VkPushConstantRange pcr;
    memset(&pcr, 0, sizeof(pcr));
    pcr.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    pcr.offset = 0u;
    pcr.size = push_const_bytes;

    VkPipelineLayoutCreateInfo plci;
    memset(&plci, 0, sizeof(plci));
    plci.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO;
    plci.setLayoutCount = 1u;
    plci.pSetLayouts = &out->dsl;
    plci.pushConstantRangeCount = push_const_bytes ? 1u : 0u;
    plci.pPushConstantRanges = push_const_bytes ? &pcr : NULL;
    if (v->vkCreatePipelineLayout(v->device, &plci, NULL, &out->pl) != VK_SUCCESS) {
        return -1;
    }

    VkComputePipelineCreateInfo cpci;
    memset(&cpci, 0, sizeof(cpci));
    cpci.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO;
    cpci.stage.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
    cpci.stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
    cpci.stage.module = out->mod;
    cpci.stage.pName = "main";
    cpci.layout = out->pl;
    if (v->vkCreateComputePipelines(v->device, VK_NULL_HANDLE, 1u, &cpci, NULL, &out->pipe) != VK_SUCCESS) {
        return -1;
    }
    return 0;
}

static void destroy_pipe(vk_ctx_t *v, vk_pipe_t *p) {
    if (p->pipe) v->vkDestroyPipeline(v->device, p->pipe, NULL);
    if (p->pl) v->vkDestroyPipelineLayout(v->device, p->pl, NULL);
    if (p->dsl) v->vkDestroyDescriptorSetLayout(v->device, p->dsl, NULL);
    if (p->mod) v->vkDestroyShaderModule(v->device, p->mod, NULL);
    memset(p, 0, sizeof(*p));
}

static int submit_and_wait(vk_ctx_t *v) {
    if (v->vkEndCommandBuffer(v->cmd_buf) != VK_SUCCESS) {
        return -1;
    }
    if (v->vkResetFences(v->device, 1u, &v->fence) != VK_SUCCESS) {
        return -1;
    }
    VkSubmitInfo si;
    memset(&si, 0, sizeof(si));
    si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
    si.commandBufferCount = 1u;
    si.pCommandBuffers = &v->cmd_buf;
    if (v->vkQueueSubmit(v->queue, 1u, &si, v->fence) != VK_SUCCESS) {
        return -1;
    }
    if (v->vkWaitForFences(v->device, 1u, &v->fence, VK_TRUE, 60000000000ULL) != VK_SUCCESS) {
        return -1;
    }
    return 0;
}

static int begin_cb(vk_ctx_t *v) {
    if (v->vkResetCommandBuffer(v->cmd_buf, 0u) != VK_SUCCESS) {
        return -1;
    }
    VkCommandBufferBeginInfo bi;
    memset(&bi, 0, sizeof(bi));
    bi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    bi.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    return (v->vkBeginCommandBuffer(v->cmd_buf, &bi) == VK_SUCCESS) ? 0 : -1;
}

static void cmd_transition_image(vk_ctx_t *v, vk_img_t *im, VkImageLayout new_layout,
                                 VkAccessFlags src_acc, VkAccessFlags dst_acc,
                                 VkPipelineStageFlags src_stg, VkPipelineStageFlags dst_stg) {
    VkImageMemoryBarrier b;
    memset(&b, 0, sizeof(b));
    b.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER;
    b.srcAccessMask = src_acc;
    b.dstAccessMask = dst_acc;
    b.oldLayout = im->layout;
    b.newLayout = new_layout;
    b.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    b.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
    b.image = im->img;
    b.subresourceRange.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
    b.subresourceRange.levelCount = 1u;
    b.subresourceRange.layerCount = 1u;
    v->vkCmdPipelineBarrier(v->cmd_buf, src_stg, dst_stg, 0u, 0u, NULL, 0u, NULL, 1u, &b);
    im->layout = new_layout;
}

static void cmd_compute_raw_barrier(vk_ctx_t *v) {
    VkMemoryBarrier mb;
    memset(&mb, 0, sizeof(mb));
    mb.sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER;
    mb.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT;
    mb.dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT;
    v->vkCmdPipelineBarrier(
        v->cmd_buf,
        VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
        VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
        0u, 1u, &mb, 0u, NULL, 0u, NULL
    );
}

static void print_usage(void) {
    out_printf("Usage: android_gpu_microbench [--iters N] [--quick] [--json] [--blur-width W] [--blur-height H]\n");
}

int main(int argc, char **argv) {
    vgb_config_t cfg;
    if (vgb_parse_cli_args(argc, (const char *const *)argv, &cfg) != 0) {
        err_printf("Invalid CLI arguments.\n");
        print_usage();
        return 2;
    }
    if (cfg.show_help) {
        print_usage();
        return 0;
    }

    vk_ctx_t vk;
    char err_buf[256];
    err_buf[0] = '\0';
    if (init_vk_context(&vk, err_buf, sizeof(err_buf)) != 0) {
        emit_error(cfg.json, err_buf);
        destroy_vk_context(&vk);
        return 1;
    }

    const double max_buf_mib = (double)vk.props.limits.maxStorageBufferRange / (1024.0 * 1024.0);
    const size_t tg_mem_kib = (size_t)(vk.props.limits.maxComputeSharedMemorySize / 1024u);
    const uint32_t api_maj = VK_VERSION_MAJOR(vk.props.apiVersion);
    const uint32_t api_min = VK_VERSION_MINOR(vk.props.apiVersion);
    const uint32_t api_pat = VK_VERSION_PATCH(vk.props.apiVersion);

    if (!cfg.json) {
        out_printf("VULKAN_DEVICE: name=\"%s\" api=%u.%u.%u maxBuf=%.2fMiB tgMem=%zuKiB unified=%d fp16=%d/%d\n",
                   vk.props.deviceName, api_maj, api_min, api_pat,
                   max_buf_mib, tg_mem_kib, vk.is_unified_mem,
                   vk.has_fp16_alu, vk.has_fp16_storage);
    }

    /* Descriptor pool large enough for all 7 benchmarks */
    VkDescriptorPoolSize pool_sizes[3];
    pool_sizes[0].type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
    pool_sizes[0].descriptorCount = 64u;
    pool_sizes[1].type = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER;
    pool_sizes[1].descriptorCount = 16u;
    pool_sizes[2].type = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE;
    pool_sizes[2].descriptorCount = 16u;

    VkDescriptorPoolCreateInfo dpci;
    memset(&dpci, 0, sizeof(dpci));
    dpci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO;
    dpci.maxSets = 32u;
    dpci.poolSizeCount = 3u;
    dpci.pPoolSizes = pool_sizes;
    VkDescriptorPool dpool = VK_NULL_HANDLE;
    if (vk.vkCreateDescriptorPool(vk.device, &dpci, NULL, &dpool) != VK_SUCCESS) {
        emit_error(cfg.json, "vkCreateDescriptorPool failed");
        destroy_vk_context(&vk);
        return 1;
    }

    /* Create all compute pipelines */
    VkDescriptorSetLayoutBinding b1[1];
    memset(b1, 0, sizeof(b1));
    b1[0].binding = 0u; b1[0].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b1[0].descriptorCount = 1u; b1[0].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;

    VkDescriptorSetLayoutBinding b2[2];
    memset(b2, 0, sizeof(b2));
    b2[0].binding = 0u; b2[0].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b2[0].descriptorCount = 1u; b2[0].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    b2[1].binding = 1u; b2[1].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b2[1].descriptorCount = 1u; b2[1].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;

    VkDescriptorSetLayoutBinding b3[3];
    memset(b3, 0, sizeof(b3));
    b3[0].binding = 0u; b3[0].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b3[0].descriptorCount = 1u; b3[0].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    b3[1].binding = 1u; b3[1].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b3[1].descriptorCount = 1u; b3[1].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    b3[2].binding = 2u; b3[2].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER; b3[2].descriptorCount = 1u; b3[2].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;

    VkDescriptorSetLayoutBinding b_blur[2];
    memset(b_blur, 0, sizeof(b_blur));
    b_blur[0].binding = 0u; b_blur[0].descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER; b_blur[0].descriptorCount = 1u; b_blur[0].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    b_blur[1].binding = 1u; b_blur[1].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE; b_blur[1].descriptorCount = 1u; b_blur[1].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;

    vk_pipe_t p_bw_scalar, p_bw_vec4, p_fp32, p_fp16, p_noop, p_gemm, p_blur;
    memset(&p_bw_scalar, 0, sizeof(p_bw_scalar));
    memset(&p_bw_vec4, 0, sizeof(p_bw_vec4));
    memset(&p_fp32, 0, sizeof(p_fp32));
    memset(&p_fp16, 0, sizeof(p_fp16));
    memset(&p_noop, 0, sizeof(p_noop));
    memset(&p_gemm, 0, sizeof(p_gemm));
    memset(&p_blur, 0, sizeof(p_blur));

    int fp16_pipe_ok = 0;
    int fp16_use_f16_storage = 0;

    if (create_compute_pipe(&vk, k_spv_bw_scalar, sizeof(k_spv_bw_scalar), b2, 2u, 0u, &p_bw_scalar) != 0 ||
        create_compute_pipe(&vk, k_spv_bw_vec4, sizeof(k_spv_bw_vec4), b2, 2u, 0u, &p_bw_vec4) != 0 ||
        create_compute_pipe(&vk, k_spv_alu_fp32_fma, sizeof(k_spv_alu_fp32_fma), b1, 1u, 4u, &p_fp32) != 0 ||
        create_compute_pipe(&vk, k_spv_small_noop, sizeof(k_spv_small_noop), b1, 1u, 0u, &p_noop) != 0 ||
        create_compute_pipe(&vk, k_spv_gemm_tiled, sizeof(k_spv_gemm_tiled), b3, 3u, 4u, &p_gemm) != 0 ||
        create_compute_pipe(&vk, k_spv_blur_6pass, sizeof(k_spv_blur_6pass), b_blur, 2u, 16u, &p_blur) != 0) {
        emit_error(cfg.json, "Failed to create one or more Vulkan compute pipelines");
        goto cleanup;
    }

    if (vk.has_fp16_alu && vk.has_fp16_storage) {
        if (create_compute_pipe(&vk, k_spv_alu_fp16_fma, sizeof(k_spv_alu_fp16_fma), b1, 1u, 4u, &p_fp16) == 0) {
            fp16_pipe_ok = 1;
            fp16_use_f16_storage = 1;
        }
    }
    if (!fp16_pipe_ok && vk.has_fp16_alu) {
        if (create_compute_pipe(&vk, k_spv_alu_fp16_fma_f32out, sizeof(k_spv_alu_fp16_fma_f32out), b1, 1u, 4u, &p_fp16) == 0) {
            fp16_pipe_ok = 1;
            fp16_use_f16_storage = 0;
        }
    }

    vk_result_set_t rs;
    memset(&rs, 0, sizeof(rs));
    rs.json_mode = cfg.json;
    int sgemm_verified = 0;
    double sgemm_rel_err = 0.0;

    /* 1. Memory Bandwidth (64 MiB src + 64 MiB dst = 128 MiB per pass) */
    {
        const uint64_t bytes = 64ULL * 1024ULL * 1024ULL;
        vk_buf_t b_src, b_dst;
        if (create_shared_buf(&vk, bytes, &b_src) != 0 || create_shared_buf(&vk, bytes, &b_dst) != 0) {
            destroy_buf(&vk, &b_src);
            destroy_buf(&vk, &b_dst);
            emit_error(cfg.json, "Failed to allocate 64 MiB Vulkan bandwidth buffers");
            goto cleanup;
        }
        float *sp = (float *)b_src.mapped;
        const size_t n_floats = (size_t)(bytes / sizeof(float));
        for (size_t i = 0u; i < n_floats; i += 64u) {
            sp[i] = 1.5f;
        }
        memset(b_dst.mapped, 0, (size_t)bytes);

        VkDescriptorSet ds = VK_NULL_HANDLE;
        VkDescriptorSetAllocateInfo dsai;
        memset(&dsai, 0, sizeof(dsai));
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = dpool;
        dsai.descriptorSetCount = 1u;
        dsai.pSetLayouts = &p_bw_scalar.dsl;
        if (vk.vkAllocateDescriptorSets(vk.device, &dsai, &ds) != VK_SUCCESS) {
            destroy_buf(&vk, &b_src);
            destroy_buf(&vk, &b_dst);
            emit_error(cfg.json, "Failed to allocate BW descriptor set");
            goto cleanup;
        }
        VkDescriptorBufferInfo bi[2] = {
            { b_src.buf, 0u, bytes },
            { b_dst.buf, 0u, bytes },
        };
        VkWriteDescriptorSet wr[2];
        memset(wr, 0, sizeof(wr));
        for (int k = 0; k < 2; ++k) {
            wr[k].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            wr[k].dstSet = ds;
            wr[k].dstBinding = (uint32_t)k;
            wr[k].descriptorCount = 1u;
            wr[k].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
            wr[k].pBufferInfo = &bi[k];
        }
        vk.vkUpdateDescriptorSets(vk.device, 2u, wr, 0u, NULL);

        const struct { vk_pipe_t *p; uint32_t gx; uint32_t gy; const char *tag; } bw_jobs[2] = {
            { &p_bw_scalar, 1024u, 64u, "BENCH_BW_SCALAR" }, /* 1024*64*256 = 16,777,216 floats */
            { &p_bw_vec4,   16384u, 1u, "BENCH_BW_VEC4"   }, /* 16384*1*256 = 4,194,304 vec4s */
        };
        for (int j = 0; j < 2; ++j) {
            /* Warmup */
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_src); destroy_buf(&vk, &b_dst); emit_error(cfg.json, "BW warmup begin_cb failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, bw_jobs[j].p->pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, bw_jobs[j].p->pl, 0u, 1u, &ds, 0u, NULL);
            vk.vkCmdDispatch(vk.cmd_buf, bw_jobs[j].gx, bw_jobs[j].gy, 1u);
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_src); destroy_buf(&vk, &b_dst); emit_error(cfg.json, "BW warmup submit failed"); goto cleanup; }

            double t0 = now_ms();
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_src); destroy_buf(&vk, &b_dst); emit_error(cfg.json, "BW begin_cb failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, bw_jobs[j].p->pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, bw_jobs[j].p->pl, 0u, 1u, &ds, 0u, NULL);
            for (int it = 0; it < cfg.bw_iters; ++it) {
                vk.vkCmdDispatch(vk.cmd_buf, bw_jobs[j].gx, bw_jobs[j].gy, 1u);
            }
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_src); destroy_buf(&vk, &b_dst); emit_error(cfg.json, "BW submit failed"); goto cleanup; }
            double dt = now_ms() - t0;
            double gbps = vgb_bw_gbps(bytes, cfg.bw_iters, dt);
            float check_val = ((const float *)b_dst.mapped)[0];
            char detail[128];
            snprintf(detail, sizeof(detail), "%.2f ms for %d x 128MB dst0=%.4f", dt, cfg.bw_iters, check_val);
            record_metric(&rs, bw_jobs[j].tag, gbps, "GB/s", detail);
        }
        destroy_buf(&vk, &b_src);
        destroy_buf(&vk, &b_dst);
    }

    /* 2. FP32 & FP16 ALU Throughput (GFLOPS) */
    {
        const uint32_t elems = 262144u;
        const uint32_t groups = elems / 256u;
        const uint32_t inner_iters = cfg.quick ? 512u : 1024u;
        vk_buf_t b_dst;
        if (create_shared_buf(&vk, (VkDeviceSize)elems * 16u, &b_dst) != 0) {
            emit_error(cfg.json, "Failed to allocate ALU buffer");
            goto cleanup;
        }
        VkDescriptorSet ds = VK_NULL_HANDLE;
        VkDescriptorSetAllocateInfo dsai;
        memset(&dsai, 0, sizeof(dsai));
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = dpool;
        dsai.descriptorSetCount = 1u;
        dsai.pSetLayouts = &p_fp32.dsl;
        if (vk.vkAllocateDescriptorSets(vk.device, &dsai, &ds) != VK_SUCCESS) {
            destroy_buf(&vk, &b_dst);
            emit_error(cfg.json, "Failed to allocate ALU descriptor set");
            goto cleanup;
        }
        VkDescriptorBufferInfo bi = { b_dst.buf, 0u, (VkDeviceSize)elems * 16u };
        VkWriteDescriptorSet wr;
        memset(&wr, 0, sizeof(wr));
        wr.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
        wr.dstSet = ds;
        wr.dstBinding = 0u;
        wr.descriptorCount = 1u;
        wr.descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
        wr.pBufferInfo = &bi;
        vk.vkUpdateDescriptorSets(vk.device, 1u, &wr, 0u, NULL);

        /* FP32 */
        {
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP32 warmup begin failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp32.pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp32.pl, 0u, 1u, &ds, 0u, NULL);
            vk.vkCmdPushConstants(vk.cmd_buf, p_fp32.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &inner_iters);
            vk.vkCmdDispatch(vk.cmd_buf, groups, 1u, 1u);
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP32 warmup failed"); goto cleanup; }

            double t0 = now_ms();
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP32 begin failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp32.pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp32.pl, 0u, 1u, &ds, 0u, NULL);
            vk.vkCmdPushConstants(vk.cmd_buf, p_fp32.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &inner_iters);
            for (int r = 0; r < cfg.alu_reps; ++r) {
                vk.vkCmdDispatch(vk.cmd_buf, groups, 1u, 1u);
            }
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP32 submit failed"); goto cleanup; }
            double dt = now_ms() - t0;
            double gflops = vgb_alu_gflops(elems, inner_iters, 32u, (uint32_t)cfg.alu_reps, dt);
            char detail[128];
            snprintf(detail, sizeof(detail), "%.3f TFLOPS, %.2f ms, iters=%u reps=%d",
                     gflops / 1000.0, dt, inner_iters, cfg.alu_reps);
            record_metric(&rs, "BENCH_ALU_FP32_FMA", gflops, "GFLOPS", detail);
        }

        /* FP16 */
        if (fp16_pipe_ok) {
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP16 warmup begin failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp16.pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp16.pl, 0u, 1u, &ds, 0u, NULL);
            vk.vkCmdPushConstants(vk.cmd_buf, p_fp16.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &inner_iters);
            vk.vkCmdDispatch(vk.cmd_buf, groups, 1u, 1u);
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP16 warmup failed"); goto cleanup; }

            double t0 = now_ms();
            if (begin_cb(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP16 begin failed"); goto cleanup; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp16.pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_fp16.pl, 0u, 1u, &ds, 0u, NULL);
            vk.vkCmdPushConstants(vk.cmd_buf, p_fp16.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &inner_iters);
            for (int r = 0; r < cfg.alu_reps; ++r) {
                vk.vkCmdDispatch(vk.cmd_buf, groups, 1u, 1u);
            }
            if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &b_dst); emit_error(cfg.json, "FP16 submit failed"); goto cleanup; }
            double dt = now_ms() - t0;
            double gflops = vgb_alu_gflops(elems, inner_iters, 32u, (uint32_t)cfg.alu_reps, dt);
            char detail[128];
            snprintf(detail, sizeof(detail), "%.3f TFLOPS, %.2f ms, iters=%u reps=%d f16buf=%d",
                     gflops / 1000.0, dt, inner_iters, cfg.alu_reps, fp16_use_f16_storage);
            record_metric(&rs, "BENCH_ALU_FP16_FMA", gflops, "GFLOPS", detail);
        }
        destroy_buf(&vk, &b_dst);
    }

    /* 3. Tiled SGEMM 1024x1024 with numerical verification */
    {
        const uint32_t N = 1024u;
        const VkDeviceSize mat_bytes = (VkDeviceSize)N * (VkDeviceSize)N * sizeof(float);
        vk_buf_t bA, bB, bC;
        if (create_shared_buf(&vk, mat_bytes, &bA) != 0 ||
            create_shared_buf(&vk, mat_bytes, &bB) != 0 ||
            create_shared_buf(&vk, mat_bytes, &bC) != 0) {
            destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC);
            emit_error(cfg.json, "Failed to allocate SGEMM 1024x1024 buffers");
            goto cleanup;
        }
        float *ap = (float *)bA.mapped;
        float *bp = (float *)bB.mapped;
        for (uint32_t i = 0u; i < N * N; ++i) {
            ap[i] = (float)(i & 7u) * 0.1f;
            bp[i] = (float)((i + 3u) & 7u) * 0.1f;
        }
        memset(bC.mapped, 0, (size_t)mat_bytes);

        VkDescriptorSet ds = VK_NULL_HANDLE;
        VkDescriptorSetAllocateInfo dsai;
        memset(&dsai, 0, sizeof(dsai));
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = dpool;
        dsai.descriptorSetCount = 1u;
        dsai.pSetLayouts = &p_gemm.dsl;
        if (vk.vkAllocateDescriptorSets(vk.device, &dsai, &ds) != VK_SUCCESS) {
            destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC);
            emit_error(cfg.json, "Failed to allocate SGEMM descriptor set");
            goto cleanup;
        }
        VkDescriptorBufferInfo bi[3] = {
            { bA.buf, 0u, mat_bytes },
            { bB.buf, 0u, mat_bytes },
            { bC.buf, 0u, mat_bytes },
        };
        VkWriteDescriptorSet wr[3];
        memset(wr, 0, sizeof(wr));
        for (int k = 0; k < 3; ++k) {
            wr[k].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            wr[k].dstSet = ds;
            wr[k].dstBinding = (uint32_t)k;
            wr[k].descriptorCount = 1u;
            wr[k].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
            wr[k].pBufferInfo = &bi[k];
        }
        vk.vkUpdateDescriptorSets(vk.device, 3u, wr, 0u, NULL);

        if (begin_cb(&vk) != 0) { destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC); emit_error(cfg.json, "SGEMM warmup begin failed"); goto cleanup; }
        vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_gemm.pipe);
        vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_gemm.pl, 0u, 1u, &ds, 0u, NULL);
        vk.vkCmdPushConstants(vk.cmd_buf, p_gemm.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &N);
        vk.vkCmdDispatch(vk.cmd_buf, N / 16u, N / 16u, 1u);
        if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC); emit_error(cfg.json, "SGEMM warmup failed"); goto cleanup; }

        double t0 = now_ms();
        if (begin_cb(&vk) != 0) { destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC); emit_error(cfg.json, "SGEMM begin failed"); goto cleanup; }
        vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_gemm.pipe);
        vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_gemm.pl, 0u, 1u, &ds, 0u, NULL);
        vk.vkCmdPushConstants(vk.cmd_buf, p_gemm.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 4u, &N);
        for (int r = 0; r < cfg.sgemm_reps; ++r) {
            vk.vkCmdDispatch(vk.cmd_buf, N / 16u, N / 16u, 1u);
        }
        if (submit_and_wait(&vk) != 0) { destroy_buf(&vk, &bA); destroy_buf(&vk, &bB); destroy_buf(&vk, &bC); emit_error(cfg.json, "SGEMM submit failed"); goto cleanup; }
        double dt = now_ms() - t0;
        double gflops = vgb_sgemm_gflops(N, (uint32_t)cfg.sgemm_reps, dt);
        const float c0 = ((const float *)bC.mapped)[0];
        const double ref0 = vgb_sgemm_ref_element(N, 0u, 0u);
        sgemm_rel_err = (ref0 > 0.0) ? (my_fabs((double)c0 - ref0) / ref0) : my_fabs((double)c0 - ref0);
        sgemm_verified = (sgemm_rel_err < 1e-3) ? 1 : 0;
        char detail[160];
        snprintf(detail, sizeof(detail), "%.2f ms for %d reps, C[0]=%.2f ref=%.2f err=%.2e ok=%d",
                 dt, cfg.sgemm_reps, c0, ref0, sgemm_rel_err, sgemm_verified);
        record_metric(&rs, "BENCH_SGEMM_1024", gflops, "GFLOPS", detail);

        destroy_buf(&vk, &bA);
        destroy_buf(&vk, &bB);
        destroy_buf(&vk, &bC);
    }

    /* 4. 3K Liquid Glass 6-pass Blur Chain (default 3200x2136 native violin panel) */
    {
        vgb_blur_dims_t bd;
        vgb_blur_stage_dims(cfg.blur_w, cfg.blur_h, &bd);

        VkSamplerCreateInfo sci;
        memset(&sci, 0, sizeof(sci));
        sci.sType = VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO;
        sci.magFilter = VK_FILTER_LINEAR;
        sci.minFilter = VK_FILTER_LINEAR;
        sci.mipmapMode = VK_SAMPLER_MIPMAP_MODE_NEAREST;
        sci.addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
        sci.addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
        sci.addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
        VkSampler samp = VK_NULL_HANDLE;
        if (vk.vkCreateSampler(vk.device, &sci, NULL, &samp) != VK_SUCCESS) {
            emit_error(cfg.json, "vkCreateSampler failed");
            goto cleanup;
        }

        vk_img_t imgs[6];
        memset(imgs, 0, sizeof(imgs));
        /* 0:FullA, 1:FullB, 2:HalfA, 3:HalfB, 4:QuarA, 5:QuarB */
        const uint32_t iw[6] = { bd.full_w, bd.full_w, bd.half_w, bd.half_w, bd.quar_w, bd.quar_w };
        const uint32_t ih[6] = { bd.full_h, bd.full_h, bd.half_h, bd.half_h, bd.quar_h, bd.quar_h };
        int img_ok = 1;
        for (int i = 0; i < 6; ++i) {
            if (create_blur_img(&vk, iw[i], ih[i], &imgs[i]) != 0) {
                img_ok = 0;
                break;
            }
        }
        if (!img_ok) {
            for (int i = 0; i < 6; ++i) destroy_img(&vk, &imgs[i]);
            vk.vkDestroySampler(vk.device, samp, NULL);
            emit_error(cfg.json, "Failed to allocate 6-pass blur pyramid images");
            goto cleanup;
        }

        /* Pass table matching Metal: { FullA->HalfA, HalfA->QuarA, QuarA->QuarB, QuarB->QuarA, QuarA->HalfB, HalfB->FullB } */
        const int src_idx[6] = { 0, 2, 4, 5, 4, 3 };
        const int dst_idx[6] = { 2, 4, 5, 4, 3, 1 };
        const float sx[6] = {
            1.0f / (float)bd.full_w, 1.0f / (float)bd.half_w, 1.0f / (float)bd.quar_w,
            0.0f,                    1.0f / (float)bd.quar_w, 1.0f / (float)bd.half_w
        };
        const float sy[6] = {
            0.0f,                    1.0f / (float)bd.half_h, 0.0f,
            1.0f / (float)bd.quar_h, 1.0f / (float)bd.quar_h, 0.0f
        };

        VkDescriptorSetLayout dsls[6] = { p_blur.dsl, p_blur.dsl, p_blur.dsl, p_blur.dsl, p_blur.dsl, p_blur.dsl };
        VkDescriptorSet pass_ds[6];
        VkDescriptorSetAllocateInfo dsai;
        memset(&dsai, 0, sizeof(dsai));
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = dpool;
        dsai.descriptorSetCount = 6u;
        dsai.pSetLayouts = dsls;
        if (vk.vkAllocateDescriptorSets(vk.device, &dsai, pass_ds) != VK_SUCCESS) {
            for (int i = 0; i < 6; ++i) destroy_img(&vk, &imgs[i]);
            vk.vkDestroySampler(vk.device, samp, NULL);
            emit_error(cfg.json, "Failed to allocate blur descriptor sets");
            goto cleanup;
        }
        for (int p = 0; p < 6; ++p) {
            VkDescriptorImageInfo ii_src = { samp, imgs[src_idx[p]].view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL };
            VkDescriptorImageInfo ii_dst = { VK_NULL_HANDLE, imgs[dst_idx[p]].view, VK_IMAGE_LAYOUT_GENERAL };
            VkWriteDescriptorSet wr[2];
            memset(wr, 0, sizeof(wr));
            wr[0].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            wr[0].dstSet = pass_ds[p];
            wr[0].dstBinding = 0u;
            wr[0].descriptorCount = 1u;
            wr[0].descriptorType = VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER;
            wr[0].pImageInfo = &ii_src;
            wr[1].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            wr[1].dstSet = pass_ds[p];
            wr[1].dstBinding = 1u;
            wr[1].descriptorCount = 1u;
            wr[1].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE;
            wr[1].pImageInfo = &ii_dst;
            vk.vkUpdateDescriptorSets(vk.device, 2u, wr, 0u, NULL);
        }

        /* Seed imgs[0] (FullA) with deterministic non-zero color matching Metal clear */
        if (begin_cb(&vk) != 0) {
            for (int i = 0; i < 6; ++i) destroy_img(&vk, &imgs[i]);
            vk.vkDestroySampler(vk.device, samp, NULL);
            emit_error(cfg.json, "Blur seed begin failed");
            goto cleanup;
        }
        cmd_transition_image(&vk, &imgs[0], VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
                             0u, VK_ACCESS_TRANSFER_WRITE_BIT,
                             VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT);
        VkClearColorValue ccv;
        ccv.float32[0] = 0.25f; ccv.float32[1] = 0.55f; ccv.float32[2] = 0.85f; ccv.float32[3] = 1.0f;
        VkImageSubresourceRange srr = { VK_IMAGE_ASPECT_COLOR_BIT, 0u, 1u, 0u, 1u };
        vk.vkCmdClearColorImage(vk.cmd_buf, imgs[0].img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, &ccv, 1u, &srr);
        cmd_transition_image(&vk, &imgs[0], VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL,
                             VK_ACCESS_TRANSFER_WRITE_BIT, VK_ACCESS_SHADER_READ_BIT,
                             VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT);
        if (submit_and_wait(&vk) != 0) {
            for (int i = 0; i < 6; ++i) destroy_img(&vk, &imgs[i]);
            vk.vkDestroySampler(vk.device, samp, NULL);
            emit_error(cfg.json, "Blur seed submit failed");
            goto cleanup;
        }

        /* Execute warmup + timed frames */
        double *frame_times = (double *)calloc((size_t)cfg.blur_frames, sizeof(double));
        int blur_ok = (frame_times != NULL);
        for (int f = -1; blur_ok && f < cfg.blur_frames; ++f) {
            double t0 = now_ms();
            if (begin_cb(&vk) != 0) { blur_ok = 0; break; }
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_blur.pipe);
            for (int p = 0; p < 6; ++p) {
                vk_img_t *src_im = &imgs[src_idx[p]];
                vk_img_t *dst_im = &imgs[dst_idx[p]];
                if (src_im->layout != VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL) {
                    cmd_transition_image(&vk, src_im, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL,
                                         VK_ACCESS_SHADER_WRITE_BIT, VK_ACCESS_SHADER_READ_BIT,
                                         VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT);
                }
                if (dst_im->layout != VK_IMAGE_LAYOUT_GENERAL) {
                    cmd_transition_image(&vk, dst_im, VK_IMAGE_LAYOUT_GENERAL,
                                         (dst_im->layout == VK_IMAGE_LAYOUT_UNDEFINED) ? 0u : VK_ACCESS_SHADER_READ_BIT,
                                         VK_ACCESS_SHADER_WRITE_BIT,
                                         (dst_im->layout == VK_IMAGE_LAYOUT_UNDEFINED) ? VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT : VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                         VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT);
                }
                struct { float step_x, step_y; uint32_t dw, dh; } pc = { sx[p], sy[p], dst_im->w, dst_im->h };
                vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_blur.pl, 0u, 1u, &pass_ds[p], 0u, NULL);
                vk.vkCmdPushConstants(vk.cmd_buf, p_blur.pl, VK_SHADER_STAGE_COMPUTE_BIT, 0u, 16u, &pc);
                vk.vkCmdDispatch(vk.cmd_buf, (dst_im->w + 15u) / 16u, (dst_im->h + 15u) / 16u, 1u);
            }
            if (submit_and_wait(&vk) != 0) { blur_ok = 0; break; }
            double dt = now_ms() - t0;
            if (f >= 0) {
                frame_times[f] = dt;
            }
        }
        if (blur_ok) {
            vgb_timing_stats_t st;
            vgb_compute_stats(frame_times, (size_t)cfg.blur_frames, &st);
            char detail[160];
            snprintf(detail, sizeof(detail),
                     "p50=%.2f ms p95=%.2f ms max=%.2f ms fps=%.1f res=%ux%u storage=%s",
                     st.p50_ms, st.p95_ms, st.max_ms, st.fps,
                     bd.full_w, bd.full_h, imgs[0].device_local ? "device_local" : "shared");
            record_metric(&rs, "BENCH_BLUR_3K_6PASS", st.avg_ms, "ms", detail);
            char fps_detail[96];
            snprintf(fps_detail, sizeof(fps_detail), "res=%ux%u frames=%d", bd.full_w, bd.full_h, cfg.blur_frames);
            record_metric(&rs, "BENCH_BLUR_3K_6PASS_FPS", st.fps, "FPS", fps_detail);
        }
        free(frame_times);
        for (int i = 0; i < 6; ++i) destroy_img(&vk, &imgs[i]);
        vk.vkDestroySampler(vk.device, samp, NULL);
        if (!blur_ok) {
            emit_error(cfg.json, "6-pass blur execution failed");
            goto cleanup;
        }
    }

    /* 5. Dispatch & Synchronous Submit Latency (us/dispatch, us/submit) */
    {
        vk_buf_t b_same;
        vk_buf_t b_indep[8];
        memset(&b_same, 0, sizeof(b_same));
        memset(b_indep, 0, sizeof(b_indep));
        int ok = (create_shared_buf(&vk, 4096u, &b_same) == 0);
        for (int i = 0; ok && i < 8; ++i) {
            if (create_shared_buf(&vk, 4096u, &b_indep[i]) != 0) ok = 0;
        }
        if (!ok) {
            destroy_buf(&vk, &b_same);
            for (int i = 0; i < 8; ++i) destroy_buf(&vk, &b_indep[i]);
            emit_error(cfg.json, "Failed to allocate dispatch latency buffers");
            goto cleanup;
        }
        memset(b_same.mapped, 0, 4096u);

        VkDescriptorSetLayout dsls[9];
        VkDescriptorSet dsets[9];
        for (int i = 0; i < 9; ++i) dsls[i] = p_noop.dsl;
        VkDescriptorSetAllocateInfo dsai;
        memset(&dsai, 0, sizeof(dsai));
        dsai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
        dsai.descriptorPool = dpool;
        dsai.descriptorSetCount = 9u;
        dsai.pSetLayouts = dsls;
        if (vk.vkAllocateDescriptorSets(vk.device, &dsai, dsets) != VK_SUCCESS) {
            destroy_buf(&vk, &b_same);
            for (int i = 0; i < 8; ++i) destroy_buf(&vk, &b_indep[i]);
            emit_error(cfg.json, "Failed to allocate dispatch descriptor sets");
            goto cleanup;
        }
        VkDescriptorBufferInfo bi[9];
        VkWriteDescriptorSet wr[9];
        memset(wr, 0, sizeof(wr));
        bi[0].buffer = b_same.buf; bi[0].offset = 0u; bi[0].range = 4096u;
        for (int i = 0; i < 8; ++i) {
            bi[i + 1].buffer = b_indep[i].buf; bi[i + 1].offset = 0u; bi[i + 1].range = 4096u;
        }
        for (int i = 0; i < 9; ++i) {
            wr[i].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            wr[i].dstSet = dsets[i];
            wr[i].dstBinding = 0u;
            wr[i].descriptorCount = 1u;
            wr[i].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
            wr[i].pBufferInfo = &bi[i];
        }
        vk.vkUpdateDescriptorSets(vk.device, 9u, wr, 0u, NULL);

        /* 5a. Batched RAW same-buffer dispatches with explicit RAW memory barrier */
        double t0 = now_ms();
        if (begin_cb(&vk) != 0) { ok = 0; }
        if (ok) {
            vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pipe);
            vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pl, 0u, 1u, &dsets[0], 0u, NULL);
            for (int i = 0; i < cfg.dispatch_n; ++i) {
                vk.vkCmdDispatch(vk.cmd_buf, 1u, 1u, 1u);
                if (i + 1 < cfg.dispatch_n) {
                    cmd_compute_raw_barrier(&vk);
                }
            }
            if (submit_and_wait(&vk) != 0) ok = 0;
        }
        if (ok) {
            double dt = now_ms() - t0;
            char detail[96];
            snprintf(detail, sizeof(detail), "%.2f ms for %d dispatches", dt, cfg.dispatch_n);
            record_metric(&rs, "BENCH_DISPATCH_RAW",
                          vgb_dispatch_us_per_op(dt, (uint32_t)cfg.dispatch_n), "us/dispatch", detail);
        }

        /* 5b. Batched independent-buffer dispatches (zero inter-dispatch barrier) */
        if (ok) {
            t0 = now_ms();
            if (begin_cb(&vk) != 0) { ok = 0; }
            if (ok) {
                vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pipe);
                for (int i = 0; i < cfg.dispatch_n; ++i) {
                    vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pl, 0u, 1u, &dsets[1 + (i & 7)], 0u, NULL);
                    vk.vkCmdDispatch(vk.cmd_buf, 1u, 1u, 1u);
                }
                if (submit_and_wait(&vk) != 0) ok = 0;
            }
            if (ok) {
                double dt = now_ms() - t0;
                char detail[96];
                snprintf(detail, sizeof(detail), "%.2f ms for %d dispatches", dt, cfg.dispatch_n);
                record_metric(&rs, "BENCH_DISPATCH_INDEP",
                              vgb_dispatch_us_per_op(dt, (uint32_t)cfg.dispatch_n), "us/dispatch", detail);
            }
        }

        /* 5c. Per-CB synchronous vkQueueSubmit + vkWaitForFences */
        if (ok) {
            t0 = now_ms();
            for (int i = 0; i < cfg.submit_m; ++i) {
                if (begin_cb(&vk) != 0) { ok = 0; break; }
                vk.vkCmdBindPipeline(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pipe);
                vk.vkCmdBindDescriptorSets(vk.cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, p_noop.pl, 0u, 1u, &dsets[0], 0u, NULL);
                vk.vkCmdDispatch(vk.cmd_buf, 1u, 1u, 1u);
                if (submit_and_wait(&vk) != 0) { ok = 0; break; }
            }
            if (ok) {
                double dt = now_ms() - t0;
                char detail[96];
                snprintf(detail, sizeof(detail), "%.2f ms for %d submits", dt, cfg.submit_m);
                record_metric(&rs, "BENCH_DISPATCH_SUBMIT",
                              vgb_dispatch_us_per_op(dt, (uint32_t)cfg.submit_m), "us/submit", detail);
            }
        }

        destroy_buf(&vk, &b_same);
        for (int i = 0; i < 8; ++i) destroy_buf(&vk, &b_indep[i]);
        if (!ok) {
            emit_error(cfg.json, "Dispatch latency benchmark failed");
            goto cleanup;
        }
    }

    if (cfg.json) {
        out_printf("{\n");
        out_printf("  \"tool\": \"android_gpu_microbench\",\n");
        out_printf("  \"ok\": true,\n");
        out_printf("  \"device\": {\n");
        out_printf("    \"name\": \"%s\",\n", vk.props.deviceName);
        out_printf("    \"vulkan_api\": \"%u.%u.%u\",\n", api_maj, api_min, api_pat);
        out_printf("    \"max_buffer_mib\": %.2f,\n", max_buf_mib);
        out_printf("    \"max_threadgroup_kib\": %zu,\n", tg_mem_kib);
        out_printf("    \"unified_memory\": %s,\n", vk.is_unified_mem ? "true" : "false");
        out_printf("    \"sgemm_verified\": %s,\n", sgemm_verified ? "true" : "false");
        out_printf("    \"sgemm_rel_err\": %.6e\n", sgemm_rel_err);
        out_printf("  },\n");
        out_printf("  \"benchmarks\": {\n");
        for (size_t i = 0u; i < rs.count; ++i) {
            const vk_metric_t *m = &rs.items[i];
            out_printf("    \"%s\": { \"value\": %.4f, \"unit\": \"%s\", \"detail\": \"%s\" }%s\n",
                       m->key, m->value, m->unit, m->detail,
                       (i + 1u < rs.count) ? "," : "");
        }
        out_printf("  }\n");
        out_printf("}\n");
    }

    destroy_pipe(&vk, &p_blur);
    destroy_pipe(&vk, &p_gemm);
    destroy_pipe(&vk, &p_noop);
    destroy_pipe(&vk, &p_fp16);
    destroy_pipe(&vk, &p_fp32);
    destroy_pipe(&vk, &p_bw_vec4);
    destroy_pipe(&vk, &p_bw_scalar);
    vk.vkDestroyDescriptorPool(vk.device, dpool, NULL);
    destroy_vk_context(&vk);
    return 0;

cleanup:
    destroy_pipe(&vk, &p_blur);
    destroy_pipe(&vk, &p_gemm);
    destroy_pipe(&vk, &p_noop);
    destroy_pipe(&vk, &p_fp16);
    destroy_pipe(&vk, &p_fp32);
    destroy_pipe(&vk, &p_bw_vec4);
    destroy_pipe(&vk, &p_bw_scalar);
    if (dpool) vk.vkDestroyDescriptorPool(vk.device, dpool, NULL);
    destroy_vk_context(&vk);
    return 1;
}
