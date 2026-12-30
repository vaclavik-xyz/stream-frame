// sfenc — capture ring in, H.264 out, on the headset's own video encoder.
//
// ffmpeg cannot drive this encoder (h264_v4l2m2m crashes on the iris driver), and its software path
// costs more than one CPU core that a game would rather have. This program does the same three steps
// with a fraction of the work: unwrap the eye through a lookup table, hand the frame to the V4L2
// encoder, send the result.
//
//   out 1: RTP to 127.0.0.1:<port>   the live path, forwarded to MediaMTX by the daemon
//   out 2: FLV on stdout             a copy for the muxer (HLS, recordings); dropped when it lags
//
// Commands arrive as lines on stdin: "bitrate <bits per second>". When stdin is a pipe and closes, the
// daemon is gone and this program goes too.
//
// The ring is opened read-only and nothing is ever locked: whatever happens here, the compositor
// cannot notice.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <linux/videodev2.h>
#include <math.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "steady.h"
#if defined(__ARM_NEON) && defined(__ARM_FEATURE_DOTPROD)
#include <arm_neon.h>
#define SIMD 1
#endif

#define RING_HDR 64
#define RING_SLOTS 3
#define SLOT_HDR 16
#define NBUF 4
#define RTP_PAYLOAD 1188              // 1200 on the wire: fits through a tunnel as well
#define PT 96

static volatile sig_atomic_t g_stop;
static void on_signal(int s) { (void)s; g_stop = 1; }

static void die(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fputs("sfenc: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
    exit(1);
}

static double now_mono(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}
static double now_wall(void) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

// ------------------------------------------------------------------------------------- ring

typedef struct {
    const char *path;
    const uint8_t *map;
    size_t size;
    ino_t inode;
    uint32_t w, h, slot;
    float u0, v0, u1, v1;             // which part of the whole picture the frames show
} Ring;

static void ring_close(Ring *r) {
    if (r->map) munmap((void *)r->map, r->size);
    r->map = NULL;
}

static int ring_open(Ring *r) {
    int fd = open(r->path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    uint32_t head[12];
    if (fstat(fd, &st) || pread(fd, head, sizeof head, 0) != sizeof head) { close(fd); return 0; }
    size_t need = RING_HDR + (size_t)RING_SLOTS * head[2];
    if (!head[0] || !head[1] || head[2] < SLOT_HDR + (uint64_t)head[0] * head[1] * 4 ||
        (size_t)st.st_size < need) { close(fd); return 0; }
    void *p = mmap(NULL, need, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (p == MAP_FAILED) return 0;
    ring_close(r);
    r->map = p; r->size = need; r->inode = st.st_ino;
    r->w = head[0]; r->h = head[1]; r->slot = head[2];
    r->u0 = r->v0 = 0; r->u1 = r->v1 = 1;                                  // an older layer: everything
    if (head[4] >= 2) memcpy(&r->u0, &head[6], 4 * sizeof(float));
    return 1;
}

static uint64_t ring_seq(const Ring *r, int i) {
    return __atomic_load_n((const uint64_t *)(r->map + RING_HDR + (size_t)i * r->slot), __ATOMIC_ACQUIRE);
}

// ------------------------------------------------------------------------- picture geometry

// One entry per output pixel: where the 2x2 source neighbourhood starts and how to weigh it (sum 128).
typedef struct { uint32_t off; uint8_t w[4]; } Tap;

typedef struct {
    int sw, sh;                       // size of the captured frames
    int w, h;                         // output size
    Tap *luma, *chroma;
    uint8_t *y;                       // region as luma
    uint8_t *uv;                      // region as interleaved chroma at half size
    int x0, y0, x1, y1;               // the part of the region this picture is made from; x in 16s, y even
} View;

static void tap_set(Tap *t, double u, double v, int sw, int sh) {
    // clamp so the neighbourhood always lies inside the plane
    if (u < 0) u = 0;
    if (v < 0) v = 0;
    if (u > sw - 1.001) u = sw - 1.001;
    if (v > sh - 1.001) v = sh - 1.001;
    int x = (int)u, y = (int)v;
    int fx = (int)((u - x) * 128 + .5), fy = (int)((v - y) * 128 + .5);
    int a = ((128 - fx) * (128 - fy) + 64) >> 7, b = (fx * (128 - fy) + 64) >> 7, c = ((128 - fx) * fy + 64) >> 7;
    t->off = (uint32_t)(y * sw + x);
    t->w[0] = (uint8_t)a; t->w[1] = (uint8_t)b; t->w[2] = (uint8_t)c;
    int d = 128 - a - b - c;
    if (d < 0) { t->w[0] = (uint8_t)(a + d); d = 0; }
    t->w[3] = (uint8_t)d;
}

// Output pixel -> place in the whole upright picture, 0..1 over both eyes side by side. The flat view is
// the same projection ffmpeg's v360 gets: a 180 degree fisheye seen through a 110x75 degree window.
static void project(const char *layout, double px, double py, int w, int h, double *u, double *v) {
    if (!strncmp(layout, "mono-flat", 9)) {
        double x = (2 * px / w - 1) * tan(55 * M_PI / 180), y = (2 * py / h - 1) * tan(37.5 * M_PI / 180);
        double r = hypot(x, y), t = atan(r) / (M_PI / 2);
        double k = r > 1e-9 ? t / r : 2 / M_PI;
        *u = (x * k + 1) / 4 + (strcmp(layout, "mono-flat-right") ? 0 : .5);
        *v = (y * k + 1) / 2;
    } else {
        *u = px / w * (strcmp(layout, "mono-round") ? 1 : .5);
        *v = py / h;
    }
}

static void view_init(View *g, const char *layout, const Ring *r, int w, int h) {
    memset(g, 0, sizeof *g);
    if (strncmp(layout, "mono-flat", 9) && strcmp(layout, "mono-round") && strcmp(layout, "stereo"))
        die("layout %s is not supported", layout);
    g->sw = (int)r->w & ~1; g->sh = (int)r->h & ~1;
    g->w = w; g->h = h;
    g->x1 = g->sw; g->y1 = g->sh;
    int cw2 = g->w / 2, ch2 = g->h / 2, sw2 = g->sw / 2, sh2 = g->sh / 2;
    double su = r->w / (double)(r->u1 - r->u0), sv = r->h / (double)(r->v1 - r->v0);
    g->luma = malloc(sizeof(Tap) * (size_t)g->w * g->h);
    g->chroma = malloc(sizeof(Tap) * (size_t)cw2 * ch2);
    g->y = malloc((size_t)g->sw * g->sh + 16);
    g->uv = malloc((size_t)sw2 * sh2 * 2 + 16);
    if (!g->luma || !g->chroma || !g->y || !g->uv) die("out of memory");
    double u, v;
    for (int j = 0; j < g->h; ++j)
        for (int i = 0; i < g->w; ++i) {
            project(layout, i + .5, j + .5, g->w, g->h, &u, &v);
            tap_set(&g->luma[j * g->w + i], (u - r->u0) * su - .5, (v - r->v0) * sv - .5, g->sw, g->sh);
        }
    for (int j = 0; j < ch2; ++j)
        for (int i = 0; i < cw2; ++i) {
            project(layout, 2 * i + 1, 2 * j + 1, g->w, g->h, &u, &v);
            tap_set(&g->chroma[j * cw2 + i], (u - r->u0) * su / 2 - .5, (v - r->v0) * sv / 2 - .5, sw2, sh2);
        }
}

// BGRA -> BT.709 limited range. Only this step touches the ring, which keeps the time in which the
// compositor could overwrite the slot well under a millisecond.
static void to_planes(const View *g, const uint8_t *bgra, size_t stride) {
    for (int j = g->y0; j < g->y1; ++j) {
        const uint8_t *s = bgra + (size_t)j * stride;
        uint8_t *d = g->y + (size_t)j * g->sw;
        int i = g->x0;
#ifdef SIMD
        const uint8x16_t k = vreinterpretq_u8_u32(vdupq_n_u32(16 | 157 << 8 | 47 << 16));
        const uint32x4_t base = vdupq_n_u32(16 * 256 + 128);
        for (; i + 16 <= g->x1; i += 16) {
            uint32x4_t a = vdotq_u32(base, vld1q_u8(s + i * 4), k), b = vdotq_u32(base, vld1q_u8(s + i * 4 + 16), k);
            uint32x4_t c = vdotq_u32(base, vld1q_u8(s + i * 4 + 32), k), e = vdotq_u32(base, vld1q_u8(s + i * 4 + 48), k);
            uint16x8_t lo = vcombine_u16(vshrn_n_u32(a, 8), vshrn_n_u32(b, 8));
            uint16x8_t hi = vcombine_u16(vshrn_n_u32(c, 8), vshrn_n_u32(e, 8));
            vst1q_u8(d + i, vcombine_u8(vmovn_u16(lo), vmovn_u16(hi)));
        }
#endif
        for (; i < g->x1; ++i) {
            const uint8_t *p = s + i * 4;
            d[i] = (uint8_t)((16 * p[0] + 157 * p[1] + 47 * p[2] + 16 * 256 + 128) >> 8);
        }
    }
    for (int j = g->y0 / 2; j < g->y1 / 2; ++j) {
        const uint8_t *s0 = bgra + (size_t)(2 * j) * stride, *s1 = s0 + stride;
        uint8_t *d = g->uv + (size_t)j * (g->sw / 2) * 2;
        int i = g->x0 / 2;
#ifdef SIMD
        for (; i + 8 <= g->x1 / 2; i += 8) {
            uint8x16x4_t a = vld4q_u8(s0 + i * 8), b = vld4q_u8(s1 + i * 8);
            int16x8_t c[3];
            for (int n = 0; n < 3; ++n)
                c[n] = vreinterpretq_s16_u16(vrshrq_n_u16(vpaddlq_u8(vrhaddq_u8(a.val[n], b.val[n])), 1));
            int16x8_t u = vmlaq_n_s16(vmlaq_n_s16(vmulq_n_s16(c[0], 112), c[1], -86), c[2], -26);
            int16x8_t v = vmlaq_n_s16(vmlaq_n_s16(vmulq_n_s16(c[2], 112), c[1], -102), c[0], -10);
            uint8x8x2_t out;
            out.val[0] = vqmovun_s16(vaddq_s16(vrshrq_n_s16(u, 8), vdupq_n_s16(128)));
            out.val[1] = vqmovun_s16(vaddq_s16(vrshrq_n_s16(v, 8), vdupq_n_s16(128)));
            vst2_u8(d + i * 2, out);
        }
#endif
        for (; i < g->x1 / 2; ++i) {
            const uint8_t *p = s0 + i * 8, *q = s1 + i * 8;
            int b = (p[0] + p[4] + q[0] + q[4] + 2) >> 2, gr = (p[1] + p[5] + q[1] + q[5] + 2) >> 2;
            int r = (p[2] + p[6] + q[2] + q[6] + 2) >> 2;
            d[i * 2] = (uint8_t)(((112 * b - 86 * gr - 26 * r + 128) >> 8) + 128);
            d[i * 2 + 1] = (uint8_t)(((112 * r - 102 * gr - 10 * b + 128) >> 8) + 128);
        }
    }
}

// ------------------------------------------------------------------ the view through the real lens

// With sfpose running, the picture is worked out anew for every frame: where the calm camera looks, seen
// through the lens as SteamVR describes it. Exact at every 16th pixel, straight lines in between; the
// error of that is a small fraction of a pixel.
#define BLOCK 16
typedef struct {
    PoseMap map;
    Steady steady;
    int on;
    double offset;                    // seconds from the time stamp to the pose it shows
    int nx, ny;
    int32_t *at;                      // nx*ny places in the captured frame, x and y in 1/65536 pixel
    unsigned long posed, missed;      // frames with and without a pose
    int tell;                         // file that gets the picture's rotation against the head, or -1
} Lens;

static int lens_init(Lens *l, const char *path, const char *tell, const char *layout, const View *g, double fov, double hz, int level, double offset) {
    if (!path || !*path || strncmp(layout, "mono-flat", 9) || !pose_open(&l->map, path)) return 0;
    l->steady = steady_new((Flat){l->map.f, strcmp(layout, "mono-flat-right") == 0, g->w, g->h, tan(fov / 2 * DEG)}, hz, level);
    l->offset = offset;
    l->tell = *tell ? open(tell, O_WRONLY | O_CREAT | O_CLOEXEC, 0600) : -1;
    l->nx = g->w / BLOCK + 1; l->ny = (g->h + BLOCK - 1) / BLOCK + 1;
    l->at = malloc(sizeof *l->at * 2 * (size_t)l->nx * l->ny);
    return l->on = l->at != NULL;
}

// Fills the grid for one frame and notes which part of the captured one it will need.
static void lens_aim(Lens *l, View *g, const Ring *r, uint64_t stamp) {
    int32_t lo[2] = {INT32_MAX, INT32_MAX}, hi[2] = {0, 0};
    double q[4];
    const int eye = l->steady.flat.eye;
    l->steady.flat.f = l->map.f;                                            // a restarted sfpose writes a new file
    Rot view = {{{1, 0, 0}, {0, 1, 0}, {0, 0, 1}}};                         // no pose: straight ahead, as it comes
    if (pose_at(&l->map, stamp + (uint64_t)(int64_t)(l->offset * 1e9), q)) { view = steady_view(&l->steady, q, stamp); l->posed++; }
    else { l->steady.started = 0; l->missed++; }
    if (l->tell >= 0) {                                                     // so that a gaze marker can be put right
        float m[9];
        for (int i = 0; i < 9; ++i) m[i] = (float)view.m[i / 3][i % 3];
        if (pwrite(l->tell, m, sizeof m, 0) != sizeof m) { close(l->tell); l->tell = -1; }
    }
    double su = r->w / (double)(r->u1 - r->u0), sv = r->h / (double)(r->v1 - r->v0);
    for (int j = 0; j < l->ny; ++j) for (int i = 0; i < l->nx; ++i) {
        float u, v;
        int32_t *a = l->at + 2 * (j * l->nx + i);
        if (!view_place(&l->steady.flat, view, i * BLOCK, j * BLOCK, &u, &v)) { a[0] = a[1] = INT32_MIN; continue; }
        a[0] = (int32_t)(fmin(16000, fmax(-16000, ((eye + u) / 2 - r->u0) * su)) * 65536);
        a[1] = (int32_t)(fmin(16000, fmax(-16000, (v - r->v0) * sv)) * 65536);
        for (int k = 0; k < 2; ++k) { if (a[k] < lo[k]) lo[k] = a[k]; if (a[k] > hi[k]) hi[k] = a[k]; }
    }
    // Between the points of the grid the edge may bulge a little; the neighbours used for blending come on top
    const int x0 = ((lo[0] >> 16) - 4) & ~15, y0 = ((lo[1] >> 16) - 4) & ~1, x1 = ((hi[0] >> 16) + 20) & ~15, y1 = ((hi[1] >> 16) + 6) & ~1;
    g->x0 = x0 < 0 ? 0 : x0; g->y0 = y0 < 0 ? 0 : y0;
    g->x1 = x1 > g->sw ? g->sw : x1; g->y1 = y1 > g->sh ? g->sh : y1;
}

#ifdef SIMD
// Offsets and 7-bit fractions of four places along a row; p: first x, first y, step x, step y.
static inline int32x4_t places(const int32_t p[4], int x, int32_t mx, int32_t my, int bytes, int sst, uint16x4_t *fx, uint16x4_t *fy) {
    static const int32_t steps[4] = {0, 1, 2, 3};
    const int32x4_t n = vaddq_s32(vld1q_s32(steps), vdupq_n_s32(x)), zero = vdupq_n_s32(0);
    int32x4_t px = vminq_s32(vmaxq_s32(vmlaq_n_s32(vdupq_n_s32(p[0]), n, p[2]), zero), vdupq_n_s32(mx));
    int32x4_t py = vminq_s32(vmaxq_s32(vmlaq_n_s32(vdupq_n_s32(p[1]), n, p[3]), zero), vdupq_n_s32(my));
    *fx = vshr_n_u16(vmovn_u32(vreinterpretq_u32_s32(px)), 9);
    *fy = vshr_n_u16(vmovn_u32(vreinterpretq_u32_s32(py)), 9);
    return vmlaq_n_s32(vmulq_n_s32(vshrq_n_s32(px, 16), bytes), vshrq_n_s32(py, 16), sst);
}

// The four weights of each place, summing to 128, as upper left, upper right, lower left, lower right.
static inline uint8x16x2_t weights(uint8x8_t fx, uint8x8_t fy) {
    uint8x8_t w3 = vshrn_n_u16(vmull_u8(fx, fy), 7), w1 = vsub_u8(fx, w3), w2 = vsub_u8(fy, w3);
    uint8x8_t w0 = vsub_u8(vsub_u8(vsub_u8(vdup_n_u8(128), w1), w2), w3);
    uint8x16_t up = vcombine_u8(vzip1_u8(w0, w1), vzip2_u8(w0, w1)), down = vcombine_u8(vzip1_u8(w2, w3), vzip2_u8(w2, w3));
    uint16x8_t a = vreinterpretq_u16_u8(up), b = vreinterpretq_u16_u8(down);
    return (uint8x16x2_t){{vreinterpretq_u8_u16(vzip1q_u16(a, b)), vreinterpretq_u8_u16(vzip2q_u16(a, b))}};
}

// Eight neighbours on the picture mostly come from a small patch of the panel: 16 pixels by 4 rows, which
// is one table lookup instead of sixteen loads. 0 = they do not fit into one, or it would leave the plane.
static inline int patch8(const uint8_t *src, int sst, int sh, const int32_t p[4], int x, int32_t mx, int32_t my, uint8_t *out) {
    static const int32_t steps[8] = {0, 1, 2, 3, 4, 5, 6, 7};
    const int32_t xa = p[0] + x * p[2], xb = xa + 7 * p[2], ya = p[1] + x * p[3], yb = ya + 7 * p[3];
    const int32_t x0 = (xa < xb ? xa : xb) >> 16, x1 = (xa < xb ? xb : xa) >> 16, y0 = (ya < yb ? ya : yb) >> 16, y1 = (ya < yb ? yb : ya) >> 16;
    if (x1 - x0 > 14 || y1 - y0 > 2 || x0 < 0 || y0 < 0 || x1 > mx >> 16 || y1 > my >> 16 || y0 + 4 >= sh) return 0;
    const uint8_t *q = src + (size_t)y0 * sst + x0;
    const uint8x16x4_t rows = {{vld1q_u8(q), vld1q_u8(q + sst), vld1q_u8(q + 2 * sst), vld1q_u8(q + 3 * sst)}};
    const int32x4_t n0 = vld1q_s32(steps), n1 = vld1q_s32(steps + 4), bx = vdupq_n_s32(xa - (x0 << 16)), by = vdupq_n_s32(ya - (y0 << 16));
    // places inside the patch: at most 20 bits, of which the top 7 behind the point are the weight
    uint16x8_t px = vcombine_u16(vshrn_n_u32(vreinterpretq_u32_s32(vmlaq_n_s32(bx, n0, p[2])), 9), vshrn_n_u32(vreinterpretq_u32_s32(vmlaq_n_s32(bx, n1, p[2])), 9));
    uint16x8_t py = vcombine_u16(vshrn_n_u32(vreinterpretq_u32_s32(vmlaq_n_s32(by, n0, p[3])), 9), vshrn_n_u32(vreinterpretq_u32_s32(vmlaq_n_s32(by, n1, p[3])), 9));
    const uint8x8_t m7 = vdup_n_u8(127);
    const uint8x16x2_t w = weights(vand_u8(vmovn_u16(px), m7), vand_u8(vmovn_u16(py), m7));
    const uint8x8_t at = vadd_u8(vshrn_n_u16(px, 7), vshl_n_u8(vshrn_n_u16(py, 7), 4));
    static const uint8_t near[16] = {0, 1, 16, 17, 0, 1, 16, 17, 0, 1, 16, 17, 0, 1, 16, 17};
    const uint8x16_t two = vcombine_u8(vzip1_u8(at, at), vzip2_u8(at, at)), around = vld1q_u8(near);
    const uint16x8_t t = vreinterpretq_u16_u8(two);
    const uint8x16_t lo = vqtbl4q_u8(rows, vaddq_u8(vreinterpretq_u8_u16(vzip1q_u16(t, t)), around)), hi = vqtbl4q_u8(rows, vaddq_u8(vreinterpretq_u8_u16(vzip2q_u16(t, t)), around));
    const uint32x4_t half = vdupq_n_u32(64);
    vst1_u8(out, vmovn_u16(vcombine_u16(vshrn_n_u32(vdotq_u32(half, lo, w.val[0]), 7), vshrn_n_u32(vdotq_u32(half, hi, w.val[1]), 7))));
    return 1;
}

static inline void taps8(const uint8_t *src, int sst, const int32_t p[4], int x, int32_t mx, int32_t my, uint8_t *out) {
    uint16x4_t fx[2], fy[2];
    int32_t at[8];
    vst1q_s32(at, places(p, x, mx, my, 1, sst, &fx[0], &fy[0]));
    vst1q_s32(at + 4, places(p, x + 4, mx, my, 1, sst, &fx[1], &fy[1]));
    const uint8x16x2_t w = weights(vmovn_u16(vcombine_u16(fx[0], fx[1])), vmovn_u16(vcombine_u16(fy[0], fy[1])));
    uint16x8_t a = vdupq_n_u16(0), b = a;
#define PAIR(v, lane, from) v = vld1q_lane_u16((const uint16_t *)(const void *)(from), v, lane)
    PAIR(a, 0, src + at[0]); PAIR(a, 1, src + at[0] + sst); PAIR(a, 2, src + at[1]); PAIR(a, 3, src + at[1] + sst);
    PAIR(a, 4, src + at[2]); PAIR(a, 5, src + at[2] + sst); PAIR(a, 6, src + at[3]); PAIR(a, 7, src + at[3] + sst);
    PAIR(b, 0, src + at[4]); PAIR(b, 1, src + at[4] + sst); PAIR(b, 2, src + at[5]); PAIR(b, 3, src + at[5] + sst);
    PAIR(b, 4, src + at[6]); PAIR(b, 5, src + at[6] + sst); PAIR(b, 6, src + at[7]); PAIR(b, 7, src + at[7] + sst);
#undef PAIR
    const uint32x4_t half = vdupq_n_u32(64);
    uint16x4_t lo = vshrn_n_u32(vdotq_u32(half, vreinterpretq_u8_u16(a), w.val[0]), 7), hi = vshrn_n_u32(vdotq_u32(half, vreinterpretq_u8_u16(b), w.val[1]), 7);
    vst1_u8(out, vmovn_u16(vcombine_u16(lo, hi)));
}

static inline void taps4uv(const uint8_t *src, int sst, const int32_t p[4], int x, int32_t mx, int32_t my, uint8_t *out) {
    static const uint8_t sort[16] = {0, 2, 4, 6, 1, 3, 5, 7, 8, 10, 12, 14, 9, 11, 13, 15};     // U and V apart
    uint16x4_t fx, fy;
    int32_t at[4];
    vst1q_s32(at, places(p, x, mx, my, 2, sst, &fx, &fy));
    const uint32x4_t w = vreinterpretq_u32_u8(weights(vmovn_u16(vcombine_u16(fx, fx)), vmovn_u16(vcombine_u16(fy, fy))).val[0]);
    uint32x4_t a = vdupq_n_u32(0), b = a;
#define FOUR(v, lane, from) v = vld1q_lane_u32((const uint32_t *)(const void *)(from), v, lane)
    FOUR(a, 0, src + at[0]); FOUR(a, 1, src + at[0] + sst); FOUR(a, 2, src + at[1]); FOUR(a, 3, src + at[1] + sst);
    FOUR(b, 0, src + at[2]); FOUR(b, 1, src + at[2] + sst); FOUR(b, 2, src + at[3]); FOUR(b, 3, src + at[3] + sst);
#undef FOUR
    const uint8x16_t order = vld1q_u8(sort);
    const uint32x4_t half = vdupq_n_u32(64);
    uint16x4_t lo = vshrn_n_u32(vdotq_u32(half, vqtbl1q_u8(vreinterpretq_u8_u32(a), order), vreinterpretq_u8_u32(vzip1q_u32(w, w))), 7);
    uint16x4_t hi = vshrn_n_u32(vdotq_u32(half, vqtbl1q_u8(vreinterpretq_u8_u32(b), order), vreinterpretq_u8_u32(vzip2q_u32(w, w))), 7);
    vst1_u8(out, vmovn_u16(vcombine_u16(lo, hi)));
}
#endif

// One plane, `ch` bytes a pixel, `size` pixels a block side; `half` is set for the chroma plane.
static void lens_plane(const Lens *l, const uint8_t *src, int sw, int sh, uint8_t *dst, size_t stride, int w, int h, int ch, int half) {
    const int size = BLOCK >> half, sst = sw * ch;
    const int32_t mx = (sw - 2) * 65536 + 65535, my = (sh - 2) * 65536 + 65535;
    for (int by = 0; by * size < h; ++by) for (int bx = 0; bx * size < w; ++bx) {
        const int32_t *a = l->at + 2 * (by * l->nx + bx), *b = a + 2, *c = a + 2 * l->nx, *d = c + 2;
        const int rows = h - by * size < size ? h - by * size : size;
        uint8_t *out = dst + (size_t)by * size * stride + (size_t)bx * size * ch;
        if (a[0] == INT32_MIN || b[0] == INT32_MIN || c[0] == INT32_MIN || d[0] == INT32_MIN) {
            for (int y = 0; y < rows; ++y) memset(out + (size_t)y * stride, half ? 128 : 16, (size_t)size * ch);
            continue;
        }
        const int sf = 4 - half;
        for (int y = 0; y < rows; ++y) {
            // left and right end of this row, then even steps between them
            int32_t p[4];
            for (int k = 0; k < 2; ++k) {
                int64_t le = a[k] + (((int64_t)c[k] - a[k]) * (2 * y + 1) >> (sf + 1)), ri = b[k] + (((int64_t)d[k] - b[k]) * (2 * y + 1) >> (sf + 1));
                int64_t step = (ri - le) >> sf;
                p[k] = (int32_t)(((le + step / 2) >> half) - 32768); p[2 + k] = (int32_t)(step >> half);
            }
            uint8_t *o = out + (size_t)y * stride;
            int x = 0;
#ifdef SIMD
            if (ch == 1) for (; x + 8 <= size; x += 8) { if (!patch8(src, sst, sh, p, x, mx, my, o + x)) taps8(src, sst, p, x, mx, my, o + x); }
            else for (; x + 4 <= size; x += 4) taps4uv(src, sst, p, x, mx, my, o + 2 * x);
#endif
            for (; x < size; ++x) {
                int32_t px = p[0] + x * p[2], py = p[1] + x * p[3];
                px = px < 0 ? 0 : px > mx ? mx : px; py = py < 0 ? 0 : py > my ? my : py;
                const uint8_t *s = src + (size_t)(py >> 16) * sst + (size_t)(px >> 16) * ch;
                int fx = px >> 9 & 127, fy = py >> 9 & 127, w3 = fx * fy >> 7, w1 = fx - w3, w2 = fy - w3, w0 = 128 - w1 - w2 - w3;
                for (int k = 0; k < ch; ++k)
                    o[x * ch + k] = (uint8_t)((s[k] * w0 + s[ch + k] * w1 + s[sst + k] * w2 + s[sst + ch + k] * w3 + 64) >> 7);
            }
        }
    }
}

static void lens_draw(const Lens *l, const View *g, uint8_t *dst, size_t stride, size_t uv_offset) {
    lens_plane(l, g->y, g->sw, g->sh, dst, stride, g->w, g->h, 1, 0);
    lens_plane(l, g->uv, g->sw / 2, g->sh / 2, dst + uv_offset, stride, g->w / 2, g->h / 2, 2, 1);
}

static void remap(const View *g, uint8_t *dst, size_t stride, size_t uv_offset) {
    const int sw = g->sw, sw2 = g->sw / 2;
    for (int j = 0; j < g->h; ++j) {
        const Tap *t = g->luma + (size_t)j * g->w;
        uint8_t *d = dst + (size_t)j * stride;
        int i = 0;
#ifdef SIMD
        for (; i + 8 <= g->w; i += 8, t += 8) {
            uint16_t px[16];
            for (int n = 0; n < 8; ++n) {
                memcpy(&px[2 * n], g->y + t[n].off, 2);
                memcpy(&px[2 * n + 1], g->y + t[n].off + sw, 2);
            }
            uint32x4x2_t a = vld2q_u32((const uint32_t *)t), b = vld2q_u32((const uint32_t *)(t + 4));
            const uint8x16_t p0 = vreinterpretq_u8_u16(vld1q_u16(px)), p1 = vreinterpretq_u8_u16(vld1q_u16(px + 8));
            uint32x4_t r0 = vdotq_u32(vdupq_n_u32(64), p0, vreinterpretq_u8_u32(a.val[1]));
            uint32x4_t r1 = vdotq_u32(vdupq_n_u32(64), p1, vreinterpretq_u8_u32(b.val[1]));
            vst1_u8(d + i, vmovn_u16(vcombine_u16(vshrn_n_u32(r0, 7), vshrn_n_u32(r1, 7))));
        }
#endif
        for (; i < g->w; ++i, ++t) {
            const uint8_t *p = g->y + t->off, *q = p + sw;
            d[i] = (uint8_t)((p[0] * t->w[0] + p[1] * t->w[1] + q[0] * t->w[2] + q[1] * t->w[3] + 64) >> 7);
        }
    }
    const Tap *t = g->chroma;
    for (int j = 0; j < g->h / 2; ++j) {
        uint8_t *d = dst + uv_offset + (size_t)j * stride;
        for (int i = 0; i < g->w / 2; ++i, ++t) {
            const uint8_t *p = g->uv + (size_t)t->off * 2, *q = p + sw2 * 2;
            const uint8_t *w = t->w;
            d[i * 2] = (uint8_t)((p[0] * w[0] + p[2] * w[1] + q[0] * w[2] + q[2] * w[3] + 64) >> 7);
            d[i * 2 + 1] = (uint8_t)((p[1] * w[0] + p[3] * w[1] + q[1] * w[2] + q[3] * w[3] + 64) >> 7);
        }
    }
}

// ---------------------------------------------------------------------------- V4L2 encoder

typedef struct { uint8_t *p; size_t len; } Buf;
typedef struct {
    int fd;
    Buf in[NBUF], out[NBUF];
    int nin, nout;
    size_t stride, uv_offset, frame_size;
    int free_in[NBUF], nfree;
} Codec;

static int xioctl(int fd, unsigned long req, void *arg) {
    int r;
    do r = ioctl(fd, req, arg); while (r < 0 && errno == EINTR);
    return r;
}

static int is_encoder(int fd) {
    struct v4l2_capability cap;
    if (xioctl(fd, VIDIOC_QUERYCAP, &cap) || !(cap.device_caps & V4L2_CAP_VIDEO_M2M_MPLANE)) return 0;
    struct v4l2_fmtdesc f = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE};
    for (; !xioctl(fd, VIDIOC_ENUM_FMT, &f); f.index++)
        if (f.pixelformat == V4L2_PIX_FMT_H264) return 1;
    return 0;
}

static int open_encoder(const char *wanted) {
    if (wanted && *wanted) {
        int fd = open(wanted, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) die("%s: %s", wanted, strerror(errno));
        if (!is_encoder(fd)) die("%s is not an H.264 encoder", wanted);
        return fd;
    }
    for (int i = 0; i < 64; ++i) {
        char name[32], card[64] = "", sys[80];
        // read the name first: opening a camera node just to ask what it is may power it up
        snprintf(sys, sizeof sys, "/sys/class/video4linux/video%d/name", i);
        FILE *fh = fopen(sys, "r");
        if (!fh) continue;
        if (!fgets(card, sizeof card, fh)) card[0] = 0;
        fclose(fh);
        if (!strstr(card, "enc")) continue;
        snprintf(name, sizeof name, "/dev/video%d", i);
        int fd = open(name, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        if (is_encoder(fd)) return fd;
        close(fd);
    }
    die("no H.264 encoder found");
    return -1;
}

static void set_ctrl(int fd, uint32_t id, int value, const char *name) {
    struct v4l2_control c = {.id = id, .value = value};
    if (xioctl(fd, VIDIOC_S_CTRL, &c)) fprintf(stderr, "sfenc: %s not set: %s\n", name, strerror(errno));
}

static int map_queue(int fd, uint32_t type, Buf *bufs) {
    struct v4l2_requestbuffers rb = {.count = NBUF, .type = type, .memory = V4L2_MEMORY_MMAP};
    if (xioctl(fd, VIDIOC_REQBUFS, &rb)) die("REQBUFS: %s", strerror(errno));
    int n = rb.count < NBUF ? (int)rb.count : NBUF;
    for (int i = 0; i < n; ++i) {
        struct v4l2_plane pl = {0};
        struct v4l2_buffer b = {.index = (uint32_t)i, .type = type, .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &pl};
        if (xioctl(fd, VIDIOC_QUERYBUF, &b)) die("QUERYBUF: %s", strerror(errno));
        bufs[i].len = pl.length;
        bufs[i].p = mmap(NULL, pl.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, pl.m.mem_offset);
        if (bufs[i].p == MAP_FAILED) die("mmap: %s", strerror(errno));
    }
    return n;
}

static void queue_out(Codec *c, int i) {
    struct v4l2_plane pl = {.length = (uint32_t)c->out[i].len};
    struct v4l2_buffer b = {.index = (uint32_t)i, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                            .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &pl};
    if (xioctl(c->fd, VIDIOC_QBUF, &b)) die("QBUF capture: %s", strerror(errno));
}

static void codec_open(Codec *c, const char *dev, int w, int h, int fps, int bitrate, int gop) {
    memset(c, 0, sizeof *c);
    c->fd = open_encoder(dev);
    struct v4l2_format f = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE};
    f.fmt.pix_mp.width = (uint32_t)w; f.fmt.pix_mp.height = (uint32_t)h;
    f.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_H264;
    f.fmt.pix_mp.num_planes = 1;
    f.fmt.pix_mp.plane_fmt[0].sizeimage = 2 * 1024 * 1024;
    if (xioctl(c->fd, VIDIOC_S_FMT, &f)) die("S_FMT H264: %s", strerror(errno));
    memset(&f, 0, sizeof f);
    f.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
    f.fmt.pix_mp.width = (uint32_t)w; f.fmt.pix_mp.height = (uint32_t)h;
    f.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12;
    f.fmt.pix_mp.num_planes = 1;
    f.fmt.pix_mp.colorspace = V4L2_COLORSPACE_REC709;
    f.fmt.pix_mp.ycbcr_enc = V4L2_YCBCR_ENC_709;
    f.fmt.pix_mp.quantization = V4L2_QUANTIZATION_LIM_RANGE;
    f.fmt.pix_mp.xfer_func = V4L2_XFER_FUNC_709;
    if (xioctl(c->fd, VIDIOC_S_FMT, &f)) die("S_FMT NV12: %s", strerror(errno));
    c->stride = f.fmt.pix_mp.plane_fmt[0].bytesperline;
    c->uv_offset = c->stride * f.fmt.pix_mp.height;      // the driver rounds the height up as well
    c->frame_size = f.fmt.pix_mp.plane_fmt[0].sizeimage;
    if (c->stride < (size_t)w || c->uv_offset + c->stride * (size_t)h / 2 > c->frame_size)
        die("the driver offered a buffer that is too small");
    struct v4l2_selection sel = {.type = V4L2_BUF_TYPE_VIDEO_OUTPUT, .target = V4L2_SEL_TGT_CROP,
                                 .r = {0, 0, (uint32_t)w, (uint32_t)h}};
    if (xioctl(c->fd, VIDIOC_S_SELECTION, &sel)) fprintf(stderr, "sfenc: crop not set: %s\n", strerror(errno));
    for (int q = 0; q < 2; ++q) {
        struct v4l2_streamparm p = {.type = q ? V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE : V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE};
        // the union member is the same shape for both directions
        p.parm.output.timeperframe.numerator = 1;
        p.parm.output.timeperframe.denominator = (uint32_t)fps;
        if (q) { p.parm.capture.timeperframe.numerator = 1; p.parm.capture.timeperframe.denominator = (uint32_t)fps; }
        xioctl(c->fd, VIDIOC_S_PARM, &p);
    }
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_B_FRAMES, 0, "b-frames");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_BITRATE_MODE, V4L2_MPEG_VIDEO_BITRATE_MODE_CBR, "bitrate mode");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_BITRATE, bitrate, "bitrate");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_BITRATE_PEAK, bitrate, "peak bitrate");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_GOP_SIZE, gop, "gop");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_H264_PROFILE, V4L2_MPEG_VIDEO_H264_PROFILE_HIGH, "profile");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_H264_LEVEL, (w + 15) / 16 * ((h + 15) / 16) > 8704
             ? V4L2_MPEG_VIDEO_H264_LEVEL_5_1 : V4L2_MPEG_VIDEO_H264_LEVEL_4_2, "level");
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_HEADER_MODE, V4L2_MPEG_VIDEO_HEADER_MODE_JOINED_WITH_1ST_FRAME, "header mode");
    // a viewer can join at any keyframe, so each one has to bring its headers along
    set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_PREPEND_SPSPPS_TO_IDR, 1, "headers on every keyframe");
    c->nin = map_queue(c->fd, V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, c->in);
    c->nout = map_queue(c->fd, V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, c->out);
    for (int i = 0; i < c->nout; ++i) queue_out(c, i);
    for (int i = 0; i < c->nin; ++i) c->free_in[c->nfree++] = i;
    int t = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
    if (xioctl(c->fd, VIDIOC_STREAMON, &t)) die("STREAMON in: %s", strerror(errno));
    t = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
    if (xioctl(c->fd, VIDIOC_STREAMON, &t)) die("STREAMON out: %s", strerror(errno));
}

// ------------------------------------------------------------------------------ RTP output

typedef struct { int fd; struct sockaddr_in to; uint16_t seq; uint32_t ssrc; } Rtp;

static void rtp_packet(Rtp *r, uint32_t ts, int marker, const uint8_t *pre, size_t npre, const uint8_t *d, size_t n) {
    uint8_t h[12] = {0x80, (uint8_t)(PT | (marker ? 0x80 : 0)), (uint8_t)(r->seq >> 8), (uint8_t)r->seq,
                     (uint8_t)(ts >> 24), (uint8_t)(ts >> 16), (uint8_t)(ts >> 8), (uint8_t)ts,
                     (uint8_t)(r->ssrc >> 24), (uint8_t)(r->ssrc >> 16), (uint8_t)(r->ssrc >> 8), (uint8_t)r->ssrc};
    r->seq++;
    struct iovec v[3] = {{h, 12}, {(void *)pre, npre}, {(void *)d, n}};
    struct msghdr m = {.msg_name = &r->to, .msg_namelen = sizeof r->to, .msg_iov = v, .msg_iovlen = 3};
    (void)!sendmsg(r->fd, &m, 0);          // nobody listening is not our problem
}

static void rtp_nal(Rtp *r, uint32_t ts, const uint8_t *nal, size_t n, int last) {
    if (n <= RTP_PAYLOAD) { rtp_packet(r, ts, last, NULL, 0, nal, n); return; }
    uint8_t fu[2] = {(uint8_t)((nal[0] & 0xe0) | 28), 0};
    size_t pos = 1;
    while (pos < n) {
        size_t take = n - pos < RTP_PAYLOAD - 2 ? n - pos : RTP_PAYLOAD - 2;
        int end = pos + take == n;
        fu[1] = (uint8_t)((nal[0] & 0x1f) | (pos == 1 ? 0x80 : 0) | (end ? 0x40 : 0));
        rtp_packet(r, ts, last && end, fu, 2, nal + pos, take);
        pos += take;
    }
}

// ---------------------------------------------------------------- FLV copy for the muxer

// A thread and a bounded queue, because the muxer reads when it likes and a full pipe must not hold
// up the live packets. When it falls behind, whole groups are dropped and it resumes at a keyframe.
typedef struct Node { struct Node *next; size_t len; uint8_t data[]; } Node;
static struct {
    pthread_mutex_t mu; pthread_cond_t cv;
    Node *head, *tail; size_t bytes; int closing, dead, skipping, sent_header;
} g_flv = {.mu = PTHREAD_MUTEX_INITIALIZER, .cv = PTHREAD_COND_INITIALIZER};

static void *flv_writer(void *arg) {
    (void)arg;
    for (;;) {
        pthread_mutex_lock(&g_flv.mu);
        while (!g_flv.head && !g_flv.closing) pthread_cond_wait(&g_flv.cv, &g_flv.mu);
        Node *n = g_flv.head;
        if (!n) { pthread_mutex_unlock(&g_flv.mu); return NULL; }
        g_flv.head = n->next;
        if (!g_flv.head) g_flv.tail = NULL;
        g_flv.bytes -= n->len;
        pthread_mutex_unlock(&g_flv.mu);
        for (size_t at = 0; at < n->len && !g_flv.dead;) {
            ssize_t w = write(STDOUT_FILENO, n->data + at, n->len - at);
            if (w < 0 && errno == EINTR) continue;
            if (w <= 0) { g_flv.dead = 1; break; }
            at += (size_t)w;
        }
        free(n);
    }
}

static Node *flv_tag(uint32_t ms, int key, int type, size_t body) {
    Node *n = malloc(sizeof *n + 11 + 5 + body + 4);
    if (!n) return NULL;
    size_t size = 5 + body;
    n->next = NULL; n->len = 11 + size + 4;
    uint8_t *p = n->data;
    uint8_t h[16] = {9, (uint8_t)(size >> 16), (uint8_t)(size >> 8), (uint8_t)size,
                     (uint8_t)(ms >> 16), (uint8_t)(ms >> 8), (uint8_t)ms, (uint8_t)(ms >> 24), 0, 0, 0,
                     (uint8_t)(key ? 0x17 : 0x27), (uint8_t)type, 0, 0, 0};
    memcpy(p, h, 16);
    uint32_t back = (uint32_t)(11 + size);
    uint8_t t[4] = {(uint8_t)(back >> 24), (uint8_t)(back >> 16), (uint8_t)(back >> 8), (uint8_t)back};
    memcpy(p + 16 + body, t, 4);
    return n;
}

static void flv_push(Node *n) {
    pthread_mutex_lock(&g_flv.mu);
    if (g_flv.tail) g_flv.tail->next = n; else g_flv.head = n;
    g_flv.tail = n;
    g_flv.bytes += n->len;
    pthread_cond_signal(&g_flv.cv);
    pthread_mutex_unlock(&g_flv.mu);
}

typedef struct { const uint8_t *p; size_t n; } Nal;

static int split_nals(const uint8_t *d, size_t n, Nal *out, int max) {
    int count = 0;
    size_t i = 0, start = 0;
    int open = 0;
    while (i + 3 <= n) {
        if (d[i] == 0 && d[i + 1] == 0 && d[i + 2] == 1) {
            if (open && count < max) {
                size_t end = i;
                while (end > start && d[end - 1] == 0) end--;       // zeros before a start code are padding
                if (end > start) out[count++] = (Nal){d + start, end - start};
            }
            start = i + 3; open = 1; i += 3;
        } else i++;
    }
    if (open && count < max && n > start) out[count++] = (Nal){d + start, n - start};
    return count;
}

static void flv_frame(const Nal *nals, int count, uint32_t ms, int key) {
    if (g_flv.dead) return;
    pthread_mutex_lock(&g_flv.mu);
    size_t backlog = g_flv.bytes;
    pthread_mutex_unlock(&g_flv.mu);
    if (backlog > 8u * 1024 * 1024) g_flv.skipping = 1;
    if (g_flv.skipping && !(key && backlog < 1024 * 1024)) return;
    g_flv.skipping = 0;
    if (!g_flv.sent_header) {
        const Nal *sps = NULL, *pps = NULL;
        for (int i = 0; i < count; ++i) {
            if ((nals[i].p[0] & 31) == 7) sps = &nals[i];
            if ((nals[i].p[0] & 31) == 8) pps = &nals[i];
        }
        if (!sps || !pps || sps->n < 4) return;
        static const uint8_t head[13] = {'F', 'L', 'V', 1, 1, 0, 0, 0, 9, 0, 0, 0, 0};
        Node *h = malloc(sizeof *h + sizeof head);
        size_t body = 6 + 2 + sps->n + 1 + 2 + pps->n;
        Node *c = flv_tag(ms, 1, 0, body);
        if (!h || !c) { free(h); free(c); return; }
        h->next = NULL; h->len = sizeof head;
        memcpy(h->data, head, sizeof head);
        uint8_t *p = c->data + 16;
        *p++ = 1; *p++ = sps->p[1]; *p++ = sps->p[2]; *p++ = sps->p[3]; *p++ = 0xff; *p++ = 0xe1;
        *p++ = (uint8_t)(sps->n >> 8); *p++ = (uint8_t)sps->n; memcpy(p, sps->p, sps->n); p += sps->n;
        *p++ = 1; *p++ = (uint8_t)(pps->n >> 8); *p++ = (uint8_t)pps->n; memcpy(p, pps->p, pps->n);
        flv_push(h);
        flv_push(c);
        g_flv.sent_header = 1;
    }
    size_t body = 0;
    for (int i = 0; i < count; ++i) body += 4 + nals[i].n;
    Node *t = flv_tag(ms, key, 1, body);
    if (!t) return;
    uint8_t *p = t->data + 16;
    for (int i = 0; i < count; ++i) {
        uint32_t n = (uint32_t)nals[i].n;
        *p++ = (uint8_t)(n >> 24); *p++ = (uint8_t)(n >> 16); *p++ = (uint8_t)(n >> 8); *p++ = (uint8_t)n;
        memcpy(p, nals[i].p, n); p += n;
    }
    flv_push(t);
}

// -------------------------------------------------------------------------------------- main

// Returns 0 when whoever started us has gone away.
static int read_commands(Codec *c) {
    static char line[128];
    static size_t have;
    ssize_t n = read(STDIN_FILENO, line + have, sizeof line - 1 - have);
    if (n == 0) return 0;
    if (n < 0) return errno == EAGAIN || errno == EINTR;
    have += (size_t)n;
    line[have] = 0;
    for (char *end; (end = strchr(line, '\n'));) {
        int value;
        if (sscanf(line, "bitrate %d", &value) == 1 && value >= 100000) {
            set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_BITRATE, value, "bitrate");
            set_ctrl(c->fd, V4L2_CID_MPEG_VIDEO_BITRATE_PEAK, value, "peak bitrate");
        }
        have -= (size_t)(end + 1 - line);
        memmove(line, end + 1, have + 1);
    }
    if (have == sizeof line - 1) have = 0;                                  // a line that long is noise
    return 1;
}

static void write_stats(const char *path, unsigned long frames, double fps, double encode, double convert, const Lens *l) {
    char tmp[512];
    if (!path || !*path || snprintf(tmp, sizeof tmp, "%s.new", path) >= (int)sizeof tmp) return;
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    fprintf(f, "lens=%d\nposed=%lu\nmissed=%lu\n", l->on, l->posed, l->missed);
    fprintf(f, "frame=%lu\nfps=%.1f\nencode_ms=%.1f\nconvert_ms=%.1f\n", frames, fps, encode, convert);
    fclose(f);
    if (rename(tmp, path)) unlink(tmp);
}

int main(int argc, char **argv) {
    Ring ring = {.path = "/dev/shm/streamframe_frames"};
    const char *layout = "mono-flat", *device = "", *stats = "", *pose = "", *tell = "";
    double fov = 80, steady = .35, pose_offset = .020;
    // ^ a frame shows the head as it will be 20 ms after it was presented. Measured on a Steam Frame: how fast the
    //   picture turned against how fast the head did, 42 s of looking around, 18 to 22 ms in each third of it
    int level = 1;
    int fps = 60, bitrate = 10000000, port = 0, probe = 0, width = 1280, height = 720;
    double epoch = 0;
    static const struct option opts[] = {
        {"shm", 1, 0, 's'}, {"layout", 1, 0, 'l'}, {"device", 1, 0, 'd'}, {"stats", 1, 0, 't'},
        {"fps", 1, 0, 'f'}, {"bitrate", 1, 0, 'b'}, {"rtp", 1, 0, 'p'}, {"epoch", 1, 0, 'e'},
        {"pose", 1, 0, 'P'}, {"fov", 1, 0, 'F'}, {"steady", 1, 0, 'S'}, {"level", 1, 0, 'L'}, {"pose-offset", 1, 0, 'O'}, {"tell", 1, 0, 'T'},
        {"size", 1, 0, 'z'}, {"probe", 0, 0, 'q'}, {0, 0, 0, 0}};
    for (int c; (c = getopt_long(argc, argv, "", opts, NULL)) != -1;) switch (c) {
        case 's': ring.path = optarg; break;
        case 'l': layout = optarg; break;
        case 'd': device = optarg; break;
        case 't': stats = optarg; break;
        case 'f': fps = atoi(optarg); break;
        case 'b': bitrate = atoi(optarg); break;
        case 'p': port = atoi(optarg); break;
        case 'e': epoch = atof(optarg); break;
        case 'z': if (sscanf(optarg, "%dx%d", &width, &height) != 2) die("bad size"); break;
        case 'P': pose = optarg; break;
        case 'T': tell = optarg; break;
        case 'F': fov = atof(optarg); break;
        case 'S': steady = atof(optarg); break;
        case 'L': level = atoi(optarg); break;
        case 'O': pose_offset = atof(optarg) / 1e3; break;
        case 'q': probe = 1; break;
        default: return 2;
    }
    if (probe) { close(open_encoder(device)); return 0; }     // "is there an encoder I may use?"
    if (fps < 1 || fps > 240 || bitrate < 100000) die("bad fps or bitrate");
    if (!(fov >= 40 && fov <= 100) || !(steady >= 0 && steady <= 5)) die("bad field of view or steadiness");
    if (width < 96 || height < 96 || width > 8192 || height > 8192 || width % 2 || height % 2) die("bad size");

    struct sigaction sa = {.sa_handler = on_signal};
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    if (!ring_open(&ring)) die("no frames at %s", ring.path);
    const Ring first = ring;
    View view;
    view_init(&view, layout, &ring, width, height);
    Lens lens = {0};
    if (*pose && !lens_init(&lens, pose, tell, layout, &view, fov, steady, level, pose_offset))
        fprintf(stderr, "sfenc: no pose at %s, the view is approximate and follows the head\n", pose);
    Codec codec;
    // keyframes are asked for by the clock below; the encoder's own count is only a safety net
    codec_open(&codec, device, view.w, view.h, fps, bitrate, fps * 4);
    Rtp rtp = {.fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0), .ssrc = (uint32_t)getpid() * 2654435761u,
               .to = {.sin_family = AF_INET, .sin_port = htons((uint16_t)port)}};
    rtp.to.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (epoch <= 0) epoch = now_wall();
    pthread_t flv;
    if (pthread_create(&flv, NULL, flv_writer, NULL)) die("no thread");

    struct stat in;
    int commands = !fstat(STDIN_FILENO, &in) && S_ISFIFO(in.st_mode);
    if (commands) fcntl(STDIN_FILENO, F_SETFL, fcntl(STDIN_FILENO, F_GETFL) | O_NONBLOCK);

    uint64_t last = 0;
    double due = 0, last_write = 0, last_key = 0, t_stat = now_mono(), t_ring = t_stat, last_out = t_stat;
    double sum_encode = 0, sum_convert = 0;
    unsigned long frames = 0, window = 0;
    int in_flight = 0, rc = 0;

    while (!g_stop) {
        double t = now_mono();
        if (t - t_ring > 1) {
            t_ring = t;
            alarm(5);                                                       // a loop that hangs ends here; the daemon starts us again
            struct stat st;
            if (lens.on && !stat(pose, &st) && st.st_ino != lens.map.inode) pose_open(&lens.map, pose);   // a new sfpose
            if (stat(ring.path, &st) || st.st_ino != ring.inode) {          // the compositor restarted
                if (ring_open(&ring)) {
                    if (ring.w != first.w || ring.h != first.h || memcmp(&ring.u0, &first.u0, 4 * sizeof(float)))
                        break;                                              // another view: the daemon starts us again
                    last = 0;
                }
            }
        }
        // take back finished input buffers
        struct v4l2_plane pl = {0};
        struct v4l2_buffer b = {.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &pl};
        while (!xioctl(codec.fd, VIDIOC_DQBUF, &b)) codec.free_in[codec.nfree++] = (int)b.index;

        // newest frame, if one is due and there is somewhere to put it
        if (codec.nfree && t >= due) {
            uint64_t best = last;
            int slot = -1;
            for (int i = 0; i < RING_SLOTS; ++i) {
                uint64_t s = ring_seq(&ring, i);
                if (s > best) { best = s; slot = i; }
            }
            int fresh = 0;
            uint64_t taken = 0;                                             // when the compositor presented it, ns
            if (slot >= 0) {
                memcpy(&taken, ring.map + RING_HDR + (size_t)slot * ring.slot + 8, 8);
                const uint8_t *px = ring.map + RING_HDR + (size_t)slot * ring.slot + SLOT_HDR;
                if (lens.on) lens_aim(&lens, &view, &ring, taken ? taken : (uint64_t)(t * 1e9));
                to_planes(&view, px, (size_t)ring.w * 4);
                __atomic_thread_fence(__ATOMIC_ACQUIRE);
                fresh = ring_seq(&ring, slot) == best;                      // overwritten meanwhile: try again
            }
            if (fresh) {
                last = best;
                // a running deadline: 80 frames in and 60 wanted averages 60, not 40
                due = due + 1.0 / fps > t - 1.0 / fps ? due + 1.0 / fps : t - 1.0 / fps;
            }
            if (fresh || (last && t - last_write > 0.1)) {                  // a still picture keeps players alive
                int i = codec.free_in[--codec.nfree];
                if (lens.on) lens_draw(&lens, &view, codec.in[i].p, codec.stride, codec.uv_offset);
                else remap(&view, codec.in[i].p, codec.stride, codec.uv_offset);
                // count from the moment it was presented when the layer says so, not from when we saw it
                double from = fresh && t - (double)taken / 1e9 >= 0 && t - (double)taken / 1e9 < 0.5 ? (double)taken / 1e9 : t;
                double wall = now_wall() - (now_mono() - from) - epoch;
                struct v4l2_plane ip = {.bytesused = (uint32_t)codec.frame_size, .length = (uint32_t)codec.in[i].len};
                struct v4l2_buffer q = {.index = (uint32_t)i, .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
                                        .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &ip};
                if (wall < 0) wall = 0;
                // twice a second whatever the frame rate, so segments keep their length and a viewer
                // who joins while the picture stands still does not wait
                if (t - last_key >= 0.5 - 0.5 / fps) {
                    struct v4l2_control k = {.id = V4L2_CID_MPEG_VIDEO_FORCE_KEY_FRAME, .value = 1};
                    xioctl(codec.fd, VIDIOC_S_CTRL, &k);
                    last_key = t;
                }
                q.timestamp.tv_sec = (time_t)wall;
                q.timestamp.tv_usec = (suseconds_t)((wall - (double)q.timestamp.tv_sec) * 1e6);
                if (xioctl(codec.fd, VIDIOC_QBUF, &q)) { fprintf(stderr, "sfenc: QBUF: %s\n", strerror(errno)); rc = 1; break; }
                sum_convert += now_mono() - t;
                last_write = t;
                if (!in_flight++) last_out = t;
            }
        }

        struct pollfd pf = {.fd = codec.fd, .events = POLLIN};
        poll(&pf, 1, 1);                                                    // also the pace of looking at the ring
        for (;;) {
            struct v4l2_plane op = {0};
            struct v4l2_buffer o = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &op};
            if (xioctl(codec.fd, VIDIOC_DQBUF, &o)) {
                if (errno != EAGAIN) { fprintf(stderr, "sfenc: DQBUF: %s\n", strerror(errno)); rc = 1; g_stop = 1; }
                break;
            }
            if (op.bytesused > op.data_offset && !(o.flags & V4L2_BUF_FLAG_ERROR)) {
                Nal nals[64];
                int n = split_nals(codec.out[o.index].p + op.data_offset, op.bytesused - op.data_offset, nals, 64);
                double at = (double)o.timestamp.tv_sec + (double)o.timestamp.tv_usec / 1e6;
                int key = 0;
                for (int i = 0; i < n; ++i) key |= (nals[i].p[0] & 31) == 5;
                if (port) for (int i = 0; i < n; ++i)
                    rtp_nal(&rtp, (uint32_t)(uint64_t)(at * 90000), nals[i].p, nals[i].n, i == n - 1);
                flv_frame(nals, n, (uint32_t)(at * 1000), key);
                last_out = now_mono();
                sum_encode += (now_wall() - epoch) - at;
                frames++; window++;
                if (in_flight) in_flight--;
            }
            queue_out(&codec, (int)o.index);
        }
        t = now_mono();
        if (in_flight && t - last_out > 3) { fprintf(stderr, "sfenc: the encoder stopped answering\n"); rc = 1; break; }
        if (commands && !read_commands(&codec)) break;
        if (t - t_stat >= 1) {
            write_stats(stats, frames, (double)window / (t - t_stat), window ? sum_encode / (double)window * 1000 : 0,
                        window ? sum_convert / (double)window * 1000 : 0, &lens);
            t_stat = t; window = 0; sum_encode = sum_convert = 0;
        }
    }
    alarm(0);
    int ty = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
    xioctl(codec.fd, VIDIOC_STREAMOFF, &ty);
    ty = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
    xioctl(codec.fd, VIDIOC_STREAMOFF, &ty);
    close(codec.fd);
    pthread_mutex_lock(&g_flv.mu);
    g_flv.closing = 1;
    pthread_cond_signal(&g_flv.cv);
    pthread_mutex_unlock(&g_flv.mu);
    struct timespec limit;
    clock_gettime(CLOCK_REALTIME, &limit);
    limit.tv_sec += 1;
    pthread_timedjoin_np(flv, NULL, &limit);                                // a stuck muxer must not keep us
    return rc;
}
