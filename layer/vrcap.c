// vrcap — Vulkan implicit layer: copies what the compositor presents into a shared-memory ring.
//
// It runs inside the process that draws into the headset, so the rule is to do as little as possible
// there and never to wait. On vkQueuePresentKHR it records one blit of the part somebody watches and
// submits it; a thread of its own waits for the GPU and copies the pixels into the ring. When nobody
// watches, it does nothing at all.
//
// What to capture comes from the daemon through a second small shared-memory file (see "Want"). Nothing
// is ever locked between processes: both files are plain memory with sequence numbers, and a daemon that
// dies in the middle of a write costs one frame.
//
// Env (read once):
//   STREAMFRAME_CAP=1                         enable capture ("1" = on, anything else = off)
//   STREAMFRAME_CAP_SHM=/streamframe_frames   ring name (POSIX shm_open)
//   STREAMFRAME_CAP_WANT=/streamframe_want    request name
//   STREAMFRAME_CAP_W=1440, _FPS=60           used until a daemon that writes requests has been seen
//   STREAMFRAME_CAP_MAX=0                     stop after N frames (0 = unlimited)
// The old VRSTREAM_CAP_* names are still read for everything but the switch itself: the Vulkan loader
// decides whether to load this layer, and it looks for STREAMFRAME_CAP=1 as the manifest says.
#define _GNU_SOURCE
#include <fcntl.h>
#include <math.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <vulkan/vulkan.h>
#include <vulkan/vk_layer.h>

#define LOGP "/tmp/vrstream-layer.log"
#define MAX_DEV 8
#define MAX_SC 8
#define MAX_IMG 8
#define MAX_Q 16
#define SLOTS 3
#define RING_HDR 64
#define SLOT_HDR 16
#define RING_VERSION 2
#define WANT_MAGIC 0x31574653u        // "SFW1"
#define WANT_STALE 3.0                // seconds without a sign of life from the daemon

// ------------------------------------------------------------------------------ shared files

// Written by the daemon, read here. `seq` and `seq2` are equal unless a write is under way.
typedef struct {
    uint32_t magic, seq;
    uint64_t beat_ms;                 // CLOCK_MONOTONIC of the last sign of life
    uint32_t active, fps, width, generation;
    float u0, v0, u1, v1;             // part of the upright picture, 0..1 over both eyes side by side
    uint32_t seq2;
} Want;

// First bytes of the ring. Readers that only know the first four fields keep working.
typedef struct {
    uint32_t w, h, slot, active_slot;
    uint32_t version, generation;     // which request this ring answers
    float u0, v0, u1, v1;             // what part of the picture the frames show, after rounding to pixels
    uint32_t src_w, src_h;
} RingHead;

// ------------------------------------------------------------------------------------ state

typedef struct {
    PFN_vkGetDeviceProcAddr gdpa;
    PFN_vkDestroyDevice DestroyDevice;
    PFN_vkGetDeviceQueue GetDeviceQueue;
    PFN_vkGetDeviceQueue2 GetDeviceQueue2;
    PFN_vkQueuePresentKHR QueuePresentKHR;
    PFN_vkCreateSwapchainKHR CreateSwapchainKHR;
    PFN_vkDestroySwapchainKHR DestroySwapchainKHR;
    PFN_vkGetSwapchainImagesKHR GetSwapchainImagesKHR;
    PFN_vkCreateImage CreateImage;
    PFN_vkDestroyImage DestroyImage;
    PFN_vkGetImageMemoryRequirements GetImageMemoryRequirements;
    PFN_vkGetImageSubresourceLayout GetImageSubresourceLayout;
    PFN_vkAllocateMemory AllocateMemory;
    PFN_vkFreeMemory FreeMemory;
    PFN_vkBindImageMemory BindImageMemory;
    PFN_vkMapMemory MapMemory;
    PFN_vkUnmapMemory UnmapMemory;
    PFN_vkCreateCommandPool CreateCommandPool;
    PFN_vkDestroyCommandPool DestroyCommandPool;
    PFN_vkAllocateCommandBuffers AllocateCommandBuffers;
    PFN_vkBeginCommandBuffer BeginCommandBuffer;
    PFN_vkEndCommandBuffer EndCommandBuffer;
    PFN_vkCmdPipelineBarrier CmdPipelineBarrier;
    PFN_vkCmdBlitImage CmdBlitImage;
    PFN_vkQueueSubmit QueueSubmit;
    PFN_vkCreateFence CreateFence;
    PFN_vkDestroyFence DestroyFence;
    PFN_vkResetFences ResetFences;
    PFN_vkWaitForFences WaitForFences;
} Vk;

typedef struct { VkDevice dev; VkPhysicalDevice phys; Vk vk; int usable; } Dev;
typedef struct { VkQueue queue; VkDevice dev; uint32_t family; } Que;
typedef struct { VkSwapchainKHR sc; VkDevice dev; VkFormat format; VkExtent2D extent; uint32_t count; VkImage images[MAX_IMG]; } Swap;

typedef struct { int x, y, w, h; } Rect;             // in the upright picture, source pixels

// The one capture there is. `busy` hands it over: the present thread owns it at 0, the copier at 1.
typedef struct {
    Dev *d;
    uint32_t family, src_w, src_h, dst_w, dst_h, generation;
    VkFormat format;
    Rect region;
    VkImage img;
    VkDeviceMemory mem;
    const uint8_t *pixels;                           // mapped image
    size_t pitch;
    VkCommandPool pool;
    VkCommandBuffer cmd;
    VkFence fence;
    uint64_t stamp_ns;
    int ready;
    atomic_int busy;
} Cap;

static PFN_vkGetInstanceProcAddr g_gipa;
static VkInstance g_instance = VK_NULL_HANDLE;
static PFN_vkGetPhysicalDeviceMemoryProperties g_mem_props;

// Guards the tables and the capture inside this process. The present path only ever tries it.
static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static Dev g_dev[MAX_DEV];
static Que g_que[MAX_Q];
static Swap g_sc[MAX_SC];
static Cap g_cap;

static sem_t g_work;
static pthread_t g_copier;
static int g_copier_up;
static atomic_int g_copier_stop;

static int g_enabled = -1, g_max_frames, g_env_w = 1440, g_env_fps = 60;
static const char *g_ring_name = "/streamframe_frames", *g_want_name = "/streamframe_want";
static uint8_t *g_ring;
static size_t g_ring_size;
static uint64_t g_seq;
static atomic_ulong g_frames, g_dropped;

static int g_want_fd = -1, g_want_seen;
static double g_want_tried, g_deadline;

static void logmsg(const char *fmt, ...) {
    FILE *f = fopen(LOGP, "a");
    if (!f) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}
static double now_s(void) { return (double)now_ns() / 1e9; }

/* STREAMFRAME_CAP_<suffix> first, then the old VRSTREAM_CAP_<suffix>, for units written before the
 * rename (with their old manifest, which is the one that asks for VRSTREAM_CAP).
 * An empty suffix is the on/off flag itself, so it takes the bare name — appending the underscore
 * asks for VRSTREAM_CAP_ and quietly reads capture=off no matter what the unit exports. */
static const char *cap_env(const char *suffix) {
    static const char *const prefix[] = {"STREAMFRAME_CAP", "VRSTREAM_CAP"};
    for (int i = 0; i < 2; ++i) {
        char name[64];
        snprintf(name, sizeof name, "%s%s%s", prefix[i], suffix[0] ? "_" : "", suffix);
        const char *v = getenv(name);
        if (v) return v;
    }
    return NULL;
}

static int env_int(const char *suffix, int def) {
    const char *v = cap_env(suffix);
    return v ? atoi(v) : def;
}

static void read_env_once(void) {
    if (g_enabled >= 0) return;
    const char *e = cap_env("");
    g_env_w = env_int("W", 1440);
    if (g_env_w < 320) g_env_w = 320;
    g_env_fps = env_int("FPS", 60);
    if (g_env_fps < 1) g_env_fps = 60;
    g_max_frames = env_int("MAX", 0);
    if (cap_env("SHM")) g_ring_name = cap_env("SHM");
    if (cap_env("WANT")) g_want_name = cap_env("WANT");
    g_enabled = e && e[0] == '1';
    logmsg("=== vrcap 2 loaded, capture=%s ===", g_enabled ? "ON" : "off");
}

// ---------------------------------------------------------------------------- what is wanted

typedef struct { int active, fps; uint32_t width, generation; float u0, v0, u1, v1; } Order;

static void want_open(double t) {
    if (t - g_want_tried < 1.0) return;
    g_want_tried = t;
    int fd = shm_open(g_want_name, O_RDONLY, 0);
    if (fd < 0) return;
    if (g_want_fd >= 0) close(g_want_fd);
    g_want_fd = fd;
}

static Order order_now(double t) {
    Order o = {1, g_env_fps, (uint32_t)g_env_w, 0, 0, 0, 1, 1};
    if (g_want_fd < 0) want_open(t);
    if (g_want_fd < 0) return o;                             // an old daemon: capture as the env says
    // read(), not a mapping: if somebody shortened the file, a mapping would take the compositor down
    Want w = {0};
    if (pread(g_want_fd, &w, sizeof w, 0) != sizeof w || w.magic != WANT_MAGIC || w.seq != w.seq2) {
        o.active = 0;                                        // being written, or not ours; next frame
        return o;
    }
    g_want_seen = 1;
    double age = t - (double)w.beat_ms / 1e3;
    if (age > WANT_STALE) {
        o.active = 0;
        want_open(t);                                        // the file may have been replaced
        return o;
    }
    // written by another process: believe nothing
    int sane = w.u0 >= 0 && w.v0 >= 0 && w.u1 <= 1 && w.v1 <= 1 && w.u1 - w.u0 > 0.01f && w.v1 - w.v0 > 0.01f;
    o.active = w.active == 1 && sane;
    o.fps = w.fps >= 1 && w.fps <= 240 ? (int)w.fps : 60;
    o.width = w.width >= 160 && w.width <= 8192 ? w.width : 1440;
    o.generation = w.generation;
    o.u0 = w.u0; o.v0 = w.v0; o.u1 = w.u1; o.v1 = w.v1;
    return o;
}

// ------------------------------------------------------------------------------------- ring

static int ring_open(const Cap *c) {
    size_t slot = SLOT_HDR + (size_t)c->dst_w * c->dst_h * 4, need = RING_HDR + SLOTS * slot;
    if (g_ring) munmap(g_ring, g_ring_size);
    g_ring = NULL;
    // always a new file: a reader notices the new inode and never sees a frame of another size
    shm_unlink(g_ring_name);
    int fd = shm_open(g_ring_name, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0) { logmsg("ring: shm_open failed"); return 0; }
    void *p = MAP_FAILED;
    if (!ftruncate(fd, (off_t)need)) p = mmap(NULL, need, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (p == MAP_FAILED) { logmsg("ring: no memory for %zu bytes", need); return 0; }
    g_ring = p;
    g_ring_size = need;
    RingHead h = {.h = c->dst_h, .slot = (uint32_t)slot, .version = RING_VERSION, .generation = c->generation,
                  .u0 = (float)c->region.x / (float)c->src_w, .v0 = (float)c->region.y / (float)c->src_h,
                  .u1 = (float)(c->region.x + c->region.w) / (float)c->src_w,
                  .v1 = (float)(c->region.y + c->region.h) / (float)c->src_h,
                  .src_w = c->src_w, .src_h = c->src_h};
    memcpy(g_ring, &h, sizeof h);
    __atomic_store_n((uint32_t *)g_ring, c->dst_w, __ATOMIC_RELEASE);     // the width makes the header valid
    return 1;
}

static void ring_write(const Cap *c) {
    size_t row = (size_t)c->dst_w * 4, slot = SLOT_HDR + row * c->dst_h;
    uint8_t *base = g_ring + RING_HDR + (size_t)(g_seq % SLOTS) * slot;
    // 0 while the pixels change, so a reader that is still copying this slot finds out
    __atomic_store_n((uint64_t *)base, 0, __ATOMIC_RELEASE);
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    memcpy(base + 8, &c->stamp_ns, 8);
    if (c->pitch == row) memcpy(base + SLOT_HDR, c->pixels, row * c->dst_h);
    else for (uint32_t y = 0; y < c->dst_h; ++y) memcpy(base + SLOT_HDR + y * row, c->pixels + y * c->pitch, row);
    __atomic_store_n((uint64_t *)base, ++g_seq, __ATOMIC_RELEASE);
}

// ---------------------------------------------------------------------------------- copier

static void *copier(void *arg) {
    (void)arg;
    for (;;) {
        while (sem_wait(&g_work)) {}
        if (atomic_load(&g_copier_stop)) return NULL;
        Cap *c = &g_cap;
        if (atomic_load_explicit(&c->busy, memory_order_acquire) != 1) continue;
        VkResult r = VK_TIMEOUT;
        for (int i = 0; i < 20 && r == VK_TIMEOUT && !atomic_load(&g_copier_stop); ++i)
            r = c->d->vk.WaitForFences(c->d->dev, 1, &c->fence, VK_TRUE, 100000000ull);
        if (r == VK_SUCCESS) {
            ring_write(c);
            unsigned long n = atomic_fetch_add(&g_frames, 1) + 1;
            if (n % 18000 == 0) logmsg("capture: %lu frames, %lu dropped", n, atomic_load(&g_dropped));
        } else {
            logmsg("capture: the GPU did not finish (%d), capture stops", (int)r);
            __atomic_store_n(&g_enabled, 0, __ATOMIC_RELEASE);
            if (r == VK_TIMEOUT) continue;           // still running: the memory stays its own, for good
        }
        atomic_store_explicit(&c->busy, 0, memory_order_release);
    }
}

static int copier_start(void) {
    if (g_copier_up) return 1;
    pthread_attr_t a;
    struct sched_param sp = {0};
    pthread_attr_init(&a);
    // the present thread runs with real-time priority; copying pixels for a spectator must not
    pthread_attr_setinheritsched(&a, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&a, SCHED_OTHER);
    pthread_attr_setschedparam(&a, &sp);
    atomic_store(&g_copier_stop, 0);
    sem_init(&g_work, 0, 0);
    g_copier_up = pthread_create(&g_copier, &a, copier, NULL) == 0;
    pthread_attr_destroy(&a);
    if (g_copier_up) pthread_setname_np(g_copier, "streamframe");
    else logmsg("capture: no thread");
    return g_copier_up;
}

// --------------------------------------------------------------------------------- capture

// Wait (briefly) until the GPU and the copier are done with the capture. 0 = they are not.
static int cap_settle(void) {
    for (int i = 0; i < 500; ++i) {
        if (!atomic_load_explicit(&g_cap.busy, memory_order_acquire)) return 1;
        usleep(1000);
    }
    return 0;
}

static void cap_free(void) {
    Cap *c = &g_cap;
    if (!c->d) return;
    const Vk *vk = &c->d->vk;
    VkDevice dev = c->d->dev;
    if (c->fence) vk->DestroyFence(dev, c->fence, NULL);
    if (c->pool) vk->DestroyCommandPool(dev, c->pool, NULL);
    if (c->pixels) vk->UnmapMemory(dev, c->mem);
    if (c->img) vk->DestroyImage(dev, c->img, NULL);
    if (c->mem) vk->FreeMemory(dev, c->mem, NULL);
    memset(c, 0, sizeof *c);
}

static uint32_t memory_type(VkPhysicalDevice phys, uint32_t bits) {
    // Reading this memory back is all it is for. The first host-visible type on Adreno is uncached:
    // copying a frame out of it took 3 ms, out of the cached one 0.15 ms.
    static const VkMemoryPropertyFlags want[] = {
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT | VK_MEMORY_PROPERTY_HOST_CACHED_BIT,
        VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT};
    VkPhysicalDeviceMemoryProperties mp;
    g_mem_props(phys, &mp);
    for (int k = 0; k < 2; ++k)
        for (uint32_t i = 0; i < mp.memoryTypeCount; ++i)
            if ((bits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & want[k]) == want[k]) return i;
    return UINT32_MAX;
}

static int cap_build(Dev *d, uint32_t family, const Swap *s, const Order *o, Rect region, uint32_t w, uint32_t h) {
    Cap *c = &g_cap;
    cap_free();
    c->d = d; c->family = family; c->format = s->format; c->region = region;
    c->src_w = s->extent.width; c->src_h = s->extent.height; c->dst_w = w; c->dst_h = h;
    c->generation = o->generation;
    const Vk *vk = &d->vk;
    // LINEAR and mapped: the blit writes what the copier reads, no second copy on the GPU
    VkImageCreateInfo ici = {.sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO, .imageType = VK_IMAGE_TYPE_2D,
        .format = s->format, .extent = {w, h, 1}, .mipLevels = 1, .arrayLayers = 1, .samples = VK_SAMPLE_COUNT_1_BIT,
        .tiling = VK_IMAGE_TILING_LINEAR, .usage = VK_IMAGE_USAGE_TRANSFER_DST_BIT,
        .initialLayout = VK_IMAGE_LAYOUT_UNDEFINED};
    if (vk->CreateImage(d->dev, &ici, NULL, &c->img) != VK_SUCCESS) { c->img = VK_NULL_HANDLE; logmsg("capture: no image"); return 0; }
    VkMemoryRequirements mr;
    vk->GetImageMemoryRequirements(d->dev, c->img, &mr);
    VkMemoryAllocateInfo mai = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = mr.size,
                                .memoryTypeIndex = memory_type(d->phys, mr.memoryTypeBits)};
    void *map = NULL;
    if (mai.memoryTypeIndex == UINT32_MAX || vk->AllocateMemory(d->dev, &mai, NULL, &c->mem) != VK_SUCCESS) {
        c->mem = VK_NULL_HANDLE; logmsg("capture: no memory"); return 0;
    }
    if (vk->BindImageMemory(d->dev, c->img, c->mem, 0) != VK_SUCCESS ||
        vk->MapMemory(d->dev, c->mem, 0, VK_WHOLE_SIZE, 0, &map) != VK_SUCCESS) { logmsg("capture: map failed"); return 0; }
    VkImageSubresource sub = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0};
    VkSubresourceLayout lay;
    vk->GetImageSubresourceLayout(d->dev, c->img, &sub, &lay);
    c->pixels = (const uint8_t *)map + lay.offset;
    c->pitch = lay.rowPitch;
    VkCommandPoolCreateInfo pci = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
                                   .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT, .queueFamilyIndex = family};
    if (vk->CreateCommandPool(d->dev, &pci, NULL, &c->pool) != VK_SUCCESS) { c->pool = VK_NULL_HANDLE; logmsg("capture: no pool"); return 0; }
    VkCommandBufferAllocateInfo cai = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = c->pool,
                                       .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1};
    if (vk->AllocateCommandBuffers(d->dev, &cai, &c->cmd) != VK_SUCCESS) { logmsg("capture: no command buffer"); return 0; }
    // the loader puts its dispatch pointer into dispatchable objects; one made below it needs a copy
    *(void **)c->cmd = *(void **)d->dev;
    VkFenceCreateInfo fci = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    if (vk->CreateFence(d->dev, &fci, NULL, &c->fence) != VK_SUCCESS) { c->fence = VK_NULL_HANDLE; logmsg("capture: no fence"); return 0; }
    if (!ring_open(c)) return 0;
    c->ready = 1;
    logmsg("capture: %ux%u, part %d,%d %dx%d -> %ux%u, format %d", c->src_w, c->src_h, region.x, region.y,
           region.w, region.h, w, h, (int)c->format);
    return 1;
}

static void barrier(const Vk *vk, VkCommandBuffer cmd, VkImage img, VkImageLayout from, VkImageLayout to,
                    VkPipelineStageFlags s0, VkAccessFlags a0, VkPipelineStageFlags s1, VkAccessFlags a1) {
    VkImageMemoryBarrier b = {.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER, .srcAccessMask = a0, .dstAccessMask = a1,
        .oldLayout = from, .newLayout = to, .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .image = img,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1}};
    vk->CmdPipelineBarrier(cmd, s0, s1, 0, 0, NULL, 0, NULL, 1, &b);
}

static void cap_grab(Dev *d, VkQueue queue, uint32_t family, const Swap *s, uint32_t index, const Order *o) {
    Cap *c = &g_cap;
    if (index >= s->count) return;
    if (atomic_load_explicit(&c->busy, memory_order_acquire)) { atomic_fetch_add(&g_dropped, 1); return; }

    const int W = (int)s->extent.width, H = (int)s->extent.height, E = W / 2;
    Rect r = {(int)floorf(o->u0 * (float)W), (int)floorf(o->v0 * (float)H), 0, 0};
    r.w = (int)ceilf(o->u1 * (float)W) - r.x;
    r.h = (int)ceilf(o->v1 * (float)H) - r.y;
    // never larger than the source: the encoder can enlarge as well as we can, for less
    uint32_t w = o->width < (uint32_t)r.w ? o->width : (uint32_t)r.w;
    w &= ~3u;
    uint32_t h = (uint32_t)((uint64_t)r.h * w / (uint32_t)r.w) & ~1u;
    if (w < 16 || h < 16) return;
    if (!c->ready || c->d != d || c->family != family || c->src_w != (uint32_t)W || c->src_h != (uint32_t)H ||
        c->format != s->format || c->dst_w != w || c->dst_h != h || c->generation != o->generation ||
        memcmp(&c->region, &r, sizeof r)) {
        if (!cap_build(d, family, s, o, r, w, h)) {
            cap_free();
            __atomic_store_n(&g_enabled, 0, __ATOMIC_RELEASE);        // trying again every frame would only hurt
            return;
        }
    }
    const Vk *vk = &d->vk;
    VkImage src = s->images[index];
    VkCommandBufferBeginInfo bi = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
                                   .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
    if (vk->BeginCommandBuffer(c->cmd, &bi) != VK_SUCCESS) return;
    // ALL_COMMANDS: everything submitted before us on this queue, the rendering of this image included
    barrier(vk, c->cmd, src, VK_IMAGE_LAYOUT_PRESENT_SRC_KHR, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,
            VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_WRITE_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_ACCESS_TRANSFER_READ_BIT);
    barrier(vk, c->cmd, c->img, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
            VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, 0, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_ACCESS_TRANSFER_WRITE_BIT);

    // The compositor delivers each eye rotated by 180 degrees. Turning them one by one keeps the left
    // eye on the left.
    VkImageBlit blits[2];
    uint32_t n = 0;
    for (int eye = 0; eye < 2; ++eye) {
        int a = r.x > eye * E ? r.x : eye * E;
        int b = r.x + r.w < (eye + 1) * E ? r.x + r.w : (eye + 1) * E;
        if (b <= a) continue;
        VkImageBlit *q = &blits[n++];
        memset(q, 0, sizeof *q);
        q->srcSubresource = q->dstSubresource = (VkImageSubresourceLayers){VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
        int far = (2 * eye + 1) * E;                 // upright x in this eye sits at far - x in the source
        q->srcOffsets[0] = (VkOffset3D){far - a, H - r.y, 0};
        q->srcOffsets[1] = (VkOffset3D){far - b, H - r.y - r.h, 1};
        q->dstOffsets[0] = (VkOffset3D){(int)((int64_t)(a - r.x) * w / r.w), 0, 0};
        q->dstOffsets[1] = (VkOffset3D){(int)((int64_t)(b - r.x) * w / r.w), (int)h, 1};
    }
    vk->CmdBlitImage(c->cmd, src, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, c->img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
                     n, blits, VK_FILTER_LINEAR);

    // give the image back the way we found it: it is about to be shown
    barrier(vk, c->cmd, src, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, VK_IMAGE_LAYOUT_PRESENT_SRC_KHR,
            VK_PIPELINE_STAGE_TRANSFER_BIT, VK_ACCESS_TRANSFER_READ_BIT, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_ACCESS_MEMORY_READ_BIT);
    barrier(vk, c->cmd, c->img, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_GENERAL,
            VK_PIPELINE_STAGE_TRANSFER_BIT, VK_ACCESS_TRANSFER_WRITE_BIT, VK_PIPELINE_STAGE_HOST_BIT, VK_ACCESS_HOST_READ_BIT);
    if (vk->EndCommandBuffer(c->cmd) != VK_SUCCESS) return;
    vk->ResetFences(d->dev, 1, &c->fence);
    c->stamp_ns = now_ns();
    VkSubmitInfo si = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &c->cmd};
    if (vk->QueueSubmit(queue, 1, &si, c->fence) != VK_SUCCESS) {
        logmsg("capture: submit failed, capture stops");
        __atomic_store_n(&g_enabled, 0, __ATOMIC_RELEASE);
        return;
    }
    atomic_store_explicit(&c->busy, 1, memory_order_release);
    sem_post(&g_work);
}

// ----------------------------------------------------------------------------------- hooks

static Dev *dev_find(VkDevice dev) {
    for (int i = 0; i < MAX_DEV; ++i) if (g_dev[i].dev == dev) return &g_dev[i];
    return NULL;
}

// Table lookups for calls that have to go through whatever happens. The tables only change while a
// device or swapchain is made or destroyed, and Vulkan forbids using one during that.
static Vk *vk_of(VkDevice dev) { Dev *d = dev_find(dev); return d ? &d->vk : NULL; }

static VKAPI_ATTR VkResult VKAPI_CALL cap_CreateSwapchainKHR(VkDevice dev, const VkSwapchainCreateInfoKHR *ci,
                                                             const VkAllocationCallbacks *ac, VkSwapchainKHR *sc) {
    Vk *vk = vk_of(dev);
    // Passed on exactly as asked. Reading the images would formally need TRANSFER_SRC in imageUsage, but
    // adding it could change how the display engine scans them out, and Turnip reads them without it.
    int big = ci->imageExtent.width >= 1024 && ci->imageExtent.height >= 512;
    VkResult r = vk->CreateSwapchainKHR(dev, ci, ac, sc);
    if (r != VK_SUCCESS || !big || g_enabled != 1) return r;
    Swap s = {.sc = *sc, .dev = dev, .format = ci->imageFormat, .extent = ci->imageExtent};
    uint32_t n = 0;
    if (vk->GetSwapchainImagesKHR(dev, *sc, &n, NULL) != VK_SUCCESS || !n || n > MAX_IMG ||
        vk->GetSwapchainImagesKHR(dev, *sc, &n, s.images) != VK_SUCCESS) return r;
    s.count = n;
    pthread_mutex_lock(&g_lock);
    int i = 0;
    while (i < MAX_SC && g_sc[i].sc) ++i;
    if (i < MAX_SC) g_sc[i] = s;
    pthread_mutex_unlock(&g_lock);
    logmsg("swapchain: %ux%u fmt=%d images=%u usage=0x%x", s.extent.width, s.extent.height, (int)s.format, n,
           (unsigned)ci->imageUsage);
    return r;
}

static VKAPI_ATTR void VKAPI_CALL cap_DestroySwapchainKHR(VkDevice dev, VkSwapchainKHR sc, const VkAllocationCallbacks *ac) {
    pthread_mutex_lock(&g_lock);
    for (int i = 0; i < MAX_SC; ++i)
        if (sc && g_sc[i].sc == sc) { cap_settle(); memset(&g_sc[i], 0, sizeof g_sc[i]); }   // our blit reads its image
    pthread_mutex_unlock(&g_lock);
    vk_of(dev)->DestroySwapchainKHR(dev, sc, ac);
}

static void remember_queue(VkDevice dev, uint32_t family, VkQueue queue) {
    pthread_mutex_lock(&g_lock);
    for (int i = 0; queue && i < MAX_Q; ++i)
        if (!g_que[i].queue || g_que[i].queue == queue) { g_que[i] = (Que){queue, dev, family}; break; }
    pthread_mutex_unlock(&g_lock);
}

static VKAPI_ATTR void VKAPI_CALL cap_GetDeviceQueue(VkDevice dev, uint32_t family, uint32_t index, VkQueue *queue) {
    vk_of(dev)->GetDeviceQueue(dev, family, index, queue);
    remember_queue(dev, family, *queue);
}

static VKAPI_ATTR void VKAPI_CALL cap_GetDeviceQueue2(VkDevice dev, const VkDeviceQueueInfo2 *info, VkQueue *queue) {
    vk_of(dev)->GetDeviceQueue2(dev, info, queue);
    remember_queue(dev, info->queueFamilyIndex, *queue);
}

static VKAPI_ATTR VkResult VKAPI_CALL cap_QueuePresentKHR(VkQueue queue, const VkPresentInfoKHR *info) {
    Que *q = NULL;
    for (int i = 0; i < MAX_Q && !q; ++i) if (g_que[i].queue == queue) q = &g_que[i];
    if (!q) {                                        // a queue we never saw handed out; any device's entry fits
        for (int i = 0; i < MAX_DEV; ++i) if (g_dev[i].dev) return g_dev[i].vk.QueuePresentKHR(queue, info);
        return VK_ERROR_DEVICE_LOST;
    }
    Dev *d = dev_find(q->dev);
    // trylock: when another thread is busy here this frame is skipped, the compositor never waits
    if (__atomic_load_n(&g_enabled, __ATOMIC_ACQUIRE) == 1 && d->usable && info && !pthread_mutex_trylock(&g_lock)) {
        const Swap *s = NULL;
        uint32_t index = 0;
        for (uint32_t k = 0; k < info->swapchainCount && !s; ++k)
            for (int i = 0; i < MAX_SC && !s; ++i)
                if (g_sc[i].sc && g_sc[i].sc == info->pSwapchains[k]) { s = &g_sc[i]; index = info->pImageIndices[k]; }
        if (s) {
            double t = now_s();
            Order o = order_now(t);
            if (o.active && (!g_max_frames || atomic_load(&g_frames) < (unsigned long)g_max_frames) && copier_start()) {
                // a running deadline: 80 Hz in and 60 wanted averages 60, not 40
                double step = 1.0 / o.fps;
                if (t + 1e-4 >= g_deadline) {
                    g_deadline = g_deadline + step > t - step ? g_deadline + step : t;
                    cap_grab(d, queue, q->family, s, index, &o);
                }
            }
        }
        pthread_mutex_unlock(&g_lock);
    }
    return d->vk.QueuePresentKHR(queue, info);
}

static VKAPI_ATTR void VKAPI_CALL cap_DestroyDevice(VkDevice dev, const VkAllocationCallbacks *ac) {
    Dev *d = dev_find(dev);
    if (!d) return;
    pthread_mutex_lock(&g_lock);
    if (g_cap.d == d) {
        if (cap_settle()) cap_free();
        if (g_copier_up) {
            atomic_store(&g_copier_stop, 1);
            sem_post(&g_work);
            pthread_join(g_copier, NULL);
            g_copier_up = 0;
        }
    }
    for (int i = 0; i < MAX_SC; ++i) if (g_sc[i].dev == dev) memset(&g_sc[i], 0, sizeof g_sc[i]);
    for (int i = 0; i < MAX_Q; ++i) if (g_que[i].dev == dev) memset(&g_que[i], 0, sizeof g_que[i]);
    PFN_vkDestroyDevice destroy = d->vk.DestroyDevice;
    memset(d, 0, sizeof *d);
    pthread_mutex_unlock(&g_lock);
    destroy(dev, ac);
}

static const struct { const char *name; PFN_vkVoidFunction fn; } g_hooks[] = {
    {"vkQueuePresentKHR", (PFN_vkVoidFunction)cap_QueuePresentKHR},
    {"vkCreateSwapchainKHR", (PFN_vkVoidFunction)cap_CreateSwapchainKHR},
    {"vkDestroySwapchainKHR", (PFN_vkVoidFunction)cap_DestroySwapchainKHR},
    {"vkGetDeviceQueue", (PFN_vkVoidFunction)cap_GetDeviceQueue},
    {"vkGetDeviceQueue2", (PFN_vkVoidFunction)cap_GetDeviceQueue2},
    {"vkDestroyDevice", (PFN_vkVoidFunction)cap_DestroyDevice},
};

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL cap_GetDeviceProcAddr(VkDevice dev, const char *name) {
    Vk *vk = vk_of(dev);
    if (!vk) return NULL;
    PFN_vkVoidFunction next = vk->gdpa(dev, name);
    if (!strcmp(name, "vkGetDeviceProcAddr")) return (PFN_vkVoidFunction)cap_GetDeviceProcAddr;
    if (next)                                        // never offer what the device did not enable
        for (size_t i = 0; i < sizeof g_hooks / sizeof *g_hooks; ++i)
            if (!strcmp(name, g_hooks[i].name)) return g_hooks[i].fn;
    return next;
}

static VKAPI_ATTR VkResult VKAPI_CALL cap_CreateDevice(VkPhysicalDevice gpu, const VkDeviceCreateInfo *ci,
                                                       const VkAllocationCallbacks *ac, VkDevice *dev) {
    VkLayerDeviceCreateInfo *chain = (VkLayerDeviceCreateInfo *)ci->pNext;
    while (chain && !(chain->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO && chain->function == VK_LAYER_LINK_INFO))
        chain = (VkLayerDeviceCreateInfo *)chain->pNext;
    if (!chain || !chain->u.pLayerInfo) return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr gipa = chain->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    PFN_vkGetDeviceProcAddr gdpa = chain->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    chain->u.pLayerInfo = chain->u.pLayerInfo->pNext;        // the next layer has to find its own link
    PFN_vkCreateDevice create = (PFN_vkCreateDevice)gipa(g_instance, "vkCreateDevice");
    if (!create) return VK_ERROR_INITIALIZATION_FAILED;
    VkResult r = create(gpu, ci, ac, dev);
    if (r != VK_SUCCESS) return r;

    Dev d = {.dev = *dev, .phys = gpu, .usable = 1};
    d.vk.gdpa = gdpa;
#define LOAD(name) d.vk.name = (PFN_vk##name)gdpa(*dev, "vk" #name)
#define NEED(name) LOAD(name); if (!d.vk.name) d.usable = 0
    LOAD(DestroyDevice); LOAD(GetDeviceQueue); LOAD(GetDeviceQueue2);
    NEED(QueuePresentKHR); NEED(CreateSwapchainKHR); NEED(DestroySwapchainKHR); NEED(GetSwapchainImagesKHR);
    NEED(CreateImage); NEED(DestroyImage); NEED(GetImageMemoryRequirements); NEED(GetImageSubresourceLayout);
    NEED(AllocateMemory); NEED(FreeMemory); NEED(BindImageMemory); NEED(MapMemory); NEED(UnmapMemory);
    NEED(CreateCommandPool); NEED(DestroyCommandPool); NEED(AllocateCommandBuffers); NEED(BeginCommandBuffer);
    NEED(EndCommandBuffer); NEED(CmdPipelineBarrier); NEED(CmdBlitImage); NEED(QueueSubmit); NEED(CreateFence);
    NEED(DestroyFence); NEED(ResetFences); NEED(WaitForFences);
#undef NEED
#undef LOAD
    if (!g_mem_props) d.usable = 0;
    pthread_mutex_lock(&g_lock);
    int i = 0;
    while (i < MAX_DEV && g_dev[i].dev) ++i;
    if (i < MAX_DEV) g_dev[i] = d;
    pthread_mutex_unlock(&g_lock);
    if (i == MAX_DEV) {                              // cannot route its calls, so it must not exist
        d.vk.DestroyDevice(*dev, ac);
        *dev = VK_NULL_HANDLE;
        return VK_ERROR_TOO_MANY_OBJECTS;
    }
    return r;
}

static VKAPI_ATTR VkResult VKAPI_CALL cap_CreateInstance(const VkInstanceCreateInfo *ci,
                                                         const VkAllocationCallbacks *ac, VkInstance *inst) {
    read_env_once();
    VkLayerInstanceCreateInfo *chain = (VkLayerInstanceCreateInfo *)ci->pNext;
    while (chain && !(chain->sType == VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO && chain->function == VK_LAYER_LINK_INFO))
        chain = (VkLayerInstanceCreateInfo *)chain->pNext;
    if (!chain || !chain->u.pLayerInfo) return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr gipa = chain->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    chain->u.pLayerInfo = chain->u.pLayerInfo->pNext;
    PFN_vkCreateInstance create = (PFN_vkCreateInstance)gipa(NULL, "vkCreateInstance");
    if (!create) return VK_ERROR_INITIALIZATION_FAILED;
    VkResult r = create(ci, ac, inst);
    if (r != VK_SUCCESS) return r;
    g_gipa = gipa;
    g_instance = *inst;
    g_mem_props = (PFN_vkGetPhysicalDeviceMemoryProperties)gipa(*inst, "vkGetPhysicalDeviceMemoryProperties");
    return r;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL cap_GetInstanceProcAddr(VkInstance instance, const char *name) {
    if (!strcmp(name, "vkGetInstanceProcAddr")) return (PFN_vkVoidFunction)cap_GetInstanceProcAddr;
    if (!strcmp(name, "vkGetDeviceProcAddr")) return (PFN_vkVoidFunction)cap_GetDeviceProcAddr;
    if (!strcmp(name, "vkCreateInstance")) return (PFN_vkVoidFunction)cap_CreateInstance;
    if (!strcmp(name, "vkCreateDevice")) return (PFN_vkVoidFunction)cap_CreateDevice;
    for (size_t i = 0; i < sizeof g_hooks / sizeof *g_hooks; ++i)
        if (!strcmp(name, g_hooks[i].name)) return g_hooks[i].fn;
    return g_gipa ? g_gipa(instance, name) : NULL;
}

__attribute__((visibility("default"))) VKAPI_ATTR VkResult VKAPI_CALL
cap_NegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface *p) {
    if (!p || p->sType != LAYER_NEGOTIATE_INTERFACE_STRUCT) return VK_ERROR_INITIALIZATION_FAILED;
    if (p->loaderLayerInterfaceVersion > 2) p->loaderLayerInterfaceVersion = 2;
    p->pfnGetInstanceProcAddr = cap_GetInstanceProcAddr;
    p->pfnGetDeviceProcAddr = cap_GetDeviceProcAddr;
    p->pfnGetPhysicalDeviceProcAddr = NULL;
    return VK_SUCCESS;
}
