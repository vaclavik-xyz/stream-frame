/* test_present — a stand-in for the compositor, so the layer can be tested without a headset.

   Presents a known picture to a surface that shows nothing (VK_EXT_headless_surface), each eye rotated by
   180 degrees the way the compositor delivers it. In the upright picture the pixel at x,y is
   blue = x mod 256, green = y mod 256, red = 16 * (x / 256). tests/test_layer.py checks the ring.

   Usage: test_present <width> <height> <seconds> <hz> [clock]
   With "clock" the picture carries the wall clock as the block code scripts/latency_bench.py reads.
   Prints how long vkQueuePresentKHR took: that is what the layer costs its host.  */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <vulkan/vulkan.h>

#define CHECK(x) do { VkResult r_ = (x); if (r_ != VK_SUCCESS) { fprintf(stderr, "%s: %d\n", #x, (int)r_); exit(77); } } while (0)

static double now_ms(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1e3 + t.tv_nsec / 1e6; }
static int cmp(const void *a, const void *b) { double x = *(const double *)a, y = *(const double *)b; return (x > y) - (x < y); }

static void move(VkCommandBuffer cmd, VkImage img, VkImageLayout a, VkImageLayout b) {
    VkImageMemoryBarrier m = {.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER, .oldLayout = a, .newLayout = b,
        .srcAccessMask = VK_ACCESS_MEMORY_WRITE_BIT, .dstAccessMask = VK_ACCESS_MEMORY_READ_BIT | VK_ACCESS_MEMORY_WRITE_BIT,
        .image = img, .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1}};
    vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, 0, 0, 0, 0, 0, 1, &m);
}

int main(int argc, char **argv) {
    uint32_t w = argc > 1 ? (uint32_t)atoi(argv[1]) : 4320, h = argc > 2 ? (uint32_t)atoi(argv[2]) : 2160;
    double seconds = argc > 3 ? atof(argv[3]) : 2, hz = argc > 4 ? atof(argv[4]) : 80;
    const char *ie[] = {"VK_KHR_surface", "VK_EXT_headless_surface"}, *de[] = {"VK_KHR_swapchain"};
    VkApplicationInfo ai = {.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_1};
    VkInstanceCreateInfo ii = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &ai,
                               .enabledExtensionCount = 2, .ppEnabledExtensionNames = ie};
    VkInstance inst; CHECK(vkCreateInstance(&ii, 0, &inst));
    uint32_t n = 1; VkPhysicalDevice gpu; vkEnumeratePhysicalDevices(inst, &n, &gpu);
    if (!n) { fprintf(stderr, "no device\n"); return 77; }
    float one = 1;
    VkDeviceQueueCreateInfo qi = {.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueCount = 1, .pQueuePriorities = &one};
    VkDeviceCreateInfo di = {.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .queueCreateInfoCount = 1, .pQueueCreateInfos = &qi,
                             .enabledExtensionCount = 1, .ppEnabledExtensionNames = de};
    /* a second device in the same process, as SteamVR has: it must not confuse the layer */
    VkDevice other, dev; CHECK(vkCreateDevice(gpu, &di, 0, &dev)); CHECK(vkCreateDevice(gpu, &di, 0, &other));
    VkQueue queue; vkGetDeviceQueue(dev, 0, 0, &queue);
    PFN_vkCreateHeadlessSurfaceEXT mk = (PFN_vkCreateHeadlessSurfaceEXT)vkGetInstanceProcAddr(inst, "vkCreateHeadlessSurfaceEXT");
    VkHeadlessSurfaceCreateInfoEXT hi = {.sType = VK_STRUCTURE_TYPE_HEADLESS_SURFACE_CREATE_INFO_EXT};
    VkSurfaceKHR surf; CHECK(mk(inst, &hi, 0, &surf));
    VkBool32 yes = 0; vkGetPhysicalDeviceSurfaceSupportKHR(gpu, 0, surf, &yes); if (!yes) return 77;
    VkSwapchainCreateInfoKHR si = {.sType = VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR, .surface = surf, .minImageCount = 3,
        .imageFormat = VK_FORMAT_B8G8R8A8_SRGB, .imageColorSpace = VK_COLOR_SPACE_SRGB_NONLINEAR_KHR, .imageExtent = {w, h},
        .imageArrayLayers = 1, .imageUsage = VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT | VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT,
        .preTransform = VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR, .compositeAlpha = VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR,
        .presentMode = VK_PRESENT_MODE_FIFO_KHR, .clipped = 1};
    VkSwapchainKHR sc; CHECK(vkCreateSwapchainKHR(dev, &si, 0, &sc));
    VkImage img[8]; n = 8; CHECK(vkGetSwapchainImagesKHR(dev, sc, &n, img));

    VkBufferCreateInfo bi = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = (VkDeviceSize)w * h * 4, .usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT};
    VkBuffer buf; CHECK(vkCreateBuffer(dev, &bi, 0, &buf));
    VkMemoryRequirements mr; vkGetBufferMemoryRequirements(dev, buf, &mr);
    VkPhysicalDeviceMemoryProperties mp; vkGetPhysicalDeviceMemoryProperties(gpu, &mp);
    uint32_t type = 0; while (!((mr.memoryTypeBits >> type & 1) && (mp.memoryTypes[type].propertyFlags & 6) == 6)) type++;
    VkMemoryAllocateInfo ma = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = mr.size, .memoryTypeIndex = type};
    VkDeviceMemory mem; CHECK(vkAllocateMemory(dev, &ma, 0, &mem)); CHECK(vkBindBufferMemory(dev, buf, mem, 0));
    uint32_t *px; CHECK(vkMapMemory(dev, mem, 0, VK_WHOLE_SIZE, 0, (void **)&px));
    for (uint32_t y = 0; y < h; ++y) for (uint32_t x = 0; x < w; ++x) {
        uint32_t eye = x / (w / 2), sx = (2 * eye + 1) * (w / 2) - 1 - x, sy = h - 1 - y;
        px[(size_t)sy * w + sx] = (x & 255) | (y & 255) << 8 | (x >> 8 & 15) << 20 | 0xff000000u;
    }
    VkCommandPoolCreateInfo pi = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT};
    VkCommandPool pool; CHECK(vkCreateCommandPool(dev, &pi, 0, &pool));
    VkCommandBufferAllocateInfo ci = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = pool, .commandBufferCount = 1};
    VkCommandBuffer cmd; CHECK(vkAllocateCommandBuffers(dev, &ci, &cmd));
    VkFenceCreateInfo fi = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VkFence got, done; CHECK(vkCreateFence(dev, &fi, 0, &got)); CHECK(vkCreateFence(dev, &fi, 0, &done));

    int max = (int)(seconds * hz) + 1, count = 0;
    double *took = calloc((size_t)max, sizeof *took), end = now_ms() + seconds * 1e3, next = now_ms();
    while (now_ms() < end && count < max) {
        uint32_t i; CHECK(vkAcquireNextImageKHR(dev, sc, UINT64_MAX, 0, got, &i));
        vkWaitForFences(dev, 1, &got, 1, UINT64_MAX); vkResetFences(dev, 1, &got);
        if (argc > 5) {
            /* 16 bits of milliseconds in 2 rows of 8 blocks around the centre of the left eye */
            struct timespec now; clock_gettime(CLOCK_REALTIME, &now);
            uint32_t code = (uint32_t)((uint64_t)now.tv_sec * 1000 + (uint64_t)now.tv_nsec / 1000000), eye = w / 2, size = eye * 28 / 960;
            for (uint32_t bit = 0; bit < 16; ++bit)
                for (uint32_t y = 0; y < size; ++y) for (uint32_t x = 0; x < size; ++x) {
                    uint32_t ux = eye / 2 - 4 * size + bit % 8 * size + x, uy = h / 2 - size + bit / 8 * size + y;
                    px[(size_t)(h - 1 - uy) * w + eye - 1 - ux] = code >> bit & 1 ? 0xffffffffu : 0xff000000u;
                }
        }
        VkCommandBufferBeginInfo b = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
        vkBeginCommandBuffer(cmd, &b);
        move(cmd, img[i], VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
        VkBufferImageCopy c = {.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1}, .imageExtent = {w, h, 1}};
        vkCmdCopyBufferToImage(cmd, buf, img[i], VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 1, &c);
        move(cmd, img[i], VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, VK_IMAGE_LAYOUT_PRESENT_SRC_KHR);
        vkEndCommandBuffer(cmd);
        VkSubmitInfo s = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &cmd};
        CHECK(vkQueueSubmit(queue, 1, &s, done));
        VkPresentInfoKHR p = {.sType = VK_STRUCTURE_TYPE_PRESENT_INFO_KHR, .swapchainCount = 1, .pSwapchains = &sc, .pImageIndices = &i};
        double t0 = now_ms(); CHECK(vkQueuePresentKHR(queue, &p)); took[count++] = now_ms() - t0;
        vkWaitForFences(dev, 1, &done, 1, UINT64_MAX); vkResetFences(dev, 1, &done);
        next += 1e3 / hz; double wait = next - now_ms(); if (wait > 0) usleep((useconds_t)(wait * 1e3));
    }
    qsort(took, (size_t)count, sizeof *took, cmp);
    printf("presents=%d present_ms_p50=%.3f p95=%.3f max=%.3f\n", count, took[count / 2], took[count * 95 / 100], took[count - 1]);
    vkDeviceWaitIdle(dev);
    vkDestroySwapchainKHR(dev, sc, 0);
    vkDestroyFence(dev, got, 0); vkDestroyFence(dev, done, 0); vkDestroyCommandPool(dev, pool, 0);
    vkDestroyBuffer(dev, buf, 0); vkFreeMemory(dev, mem, 0);
    vkDestroyDevice(other, 0); vkDestroyDevice(dev, 0); vkDestroySurfaceKHR(inst, surf, 0); vkDestroyInstance(inst, 0);
    return 0;
}
