// sfpose — tells the encoder where the headset is looking and what its lenses do to the picture.
//
// Talks to SteamVR through the public OpenVR interface as a background application: it reads, shows
// nothing and is nobody's scene. The result is one small file in shared memory. sfenc only reads that
// file, so the program that draws the stream never touches SteamVR, and one that hangs or dies here costs
// a steady picture, not the picture.
//
// It must be ended with SIGTERM and given time. OpenVR clients share locks with the server, and one that is
// killed while it holds such a lock can take SteamVR down with it.
//
// The library is loaded at run time: no OpenVR, no program, and the stream goes on as before.
//
// How the panels are mounted is an argument (server/headpose.py reads the factory calibration). On a Steam
// Frame they are turned by some 11 degrees and point 5 degrees down and outwards, and OpenVR does not say
// so: GetProjectionRaw describes a straight box around it all and GetEyeToHeadTransform no rotation.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "sfpose.h"

// The part of openvr_capi.h this program needs. Function tables only ever change together with their
// version string, so asking for exactly this one is safe on every SteamVR that has it.
#define IVRSYSTEM "FnTable:IVRSystem_026"
#define MAX_DEVICES 64
enum { APP_BACKGROUND = 3, UNIVERSE_STANDING = 1, EVENT_QUIT = 700 };
typedef struct { float m[3][4]; } Mat34;
typedef struct { Mat34 pose; float vel[3], ang[3]; int result; uint8_t valid, connected, pad[2]; } Pose;
typedef struct { float r[2], g[2], b[2]; } Distort;
typedef struct { uint32_t type, device; float age; uint32_t data[21]; } Event;
typedef struct {
    void (*GetRecommendedRenderTargetSize)(uint32_t *, uint32_t *);
    void *GetProjectionMatrix;
    void (*GetProjectionRaw)(int, float *, float *, float *, float *);
    uint8_t (*ComputeDistortion)(int, float, float, Distort *);
    void *ComputeDistortionSet, *GetEyeToHeadTransform, *GetTimeSinceLastVsync, *GetD3D9AdapterIndex,
         *GetDXGIOutputInfo, *GetOutputDevice, *IsDisplayOnDesktop, *SetDisplayVisibility;
    void (*GetDeviceToAbsoluteTrackingPose)(int, float, Pose *, uint32_t);
    void *GetSeatedZeroPose, *GetRawZeroPose, *GetSortedTrackedDeviceIndicesOfClass;
    int (*GetTrackedDeviceActivityLevel)(uint32_t);
    void *unused18to30[13];
    uint8_t (*PollNextEvent)(Event *, uint32_t);
    void *unused32to47[16];
    void (*AcknowledgeQuit_Exiting)(void);
} System;

static volatile sig_atomic_t g_stop;
static void on_signal(int s) { (void)s; g_stop = 1; }

static uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

// ------------------------------------------------------------------------------------ lens

static const System *g_sys;

// Every question about the lens is a round trip to SteamVR's server, some 40 us. So ask for a grid over the
// panel once and work from that; between its points the lens is straight to well under a tenth of a pixel.
#define ASK 65
static double g_ray[ASK][ASK][2];

// Its answer is a place in the picture an application draws for that eye, 0..1 between the edges `raw`.
static void ask_lens(int eye, const float raw[4]) {
    for (int j = 0; j < ASK && !g_stop; ++j) for (int i = 0; i < ASK; ++i) {
        Distort d;
        memset(&d, 0, sizeof d);
        g_sys->ComputeDistortion(eye, -.1f + 1.2f * (float)i / (ASK - 1), -.1f + 1.2f * (float)j / (ASK - 1), &d);
        g_ray[j][i][0] = raw[0] + (raw[1] - raw[0]) * d.g[0];
        g_ray[j][i][1] = raw[2] + (raw[3] - raw[2]) * d.g[1];
    }
}

// Panel position (0..1, upright) -> direction as tangents, x to the right and y down.
static void ray_of(double u, double v, double *x, double *y) {
    double a = (u + .1) / 1.2 * (ASK - 1), b = (v + .1) / 1.2 * (ASK - 1);
    int i = (int)fmin(ASK - 2, fmax(0, floor(a))), j = (int)fmin(ASK - 2, fmax(0, floor(b)));
    a -= i; b -= j;
    for (int k = 0; k < 2; ++k)
        *(k ? y : x) = (g_ray[j][i][k] * (1 - a) + g_ray[j][i + 1][k] * a) * (1 - b) + (g_ray[j + 1][i][k] * (1 - a) + g_ray[j + 1][i + 1][k] * a) * b;
}

// The encoder needs the way back: for a direction, the place on the panel. Newton's method from the
// neighbour that was just solved.
static void invert_lens(PoseLens *out) {
    double ru = .5, rv = .5;
    for (int j = 0; j < LENS_N; ++j) {
        double u = ru, v = rv;
        for (int i = 0; i < LENS_N; ++i) {
            double tx = LENS_SPAN * (2.0 * i / (LENS_N - 1) - 1), ty = LENS_SPAN * (2.0 * j / (LENS_N - 1) - 1);
            for (int k = 0; k < 40; ++k) {
                const double e = 4e-3;
                double x, y, xu, yu, xv, yv;
                ray_of(u, v, &x, &y);
                ray_of(u + e, v, &xu, &yu);
                ray_of(u, v + e, &xv, &yv);
                double a = (xu - x) / e, b = (xv - x) / e, c = (yu - y) / e, d = (yv - y) / e, det = a * d - b * c;
                if (fabs(det) < 1e-9) break;
                double du = ((tx - x) * d - (ty - y) * b) / det, dv = ((ty - y) * a - (tx - x) * c) / det;
                double len = hypot(du, dv), cut = len > .1 ? .1 / len : 1;       // far from the solution: small steps
                u = fmin(fmax(u + du * cut, -.1), 1.1); v = fmin(fmax(v + dv * cut, -.1), 1.1);
                if (len < 1e-6) break;
            }
            out->uv[j][i][0] = (float)u; out->uv[j][i][1] = (float)v;
            if (!i) { ru = u; rv = v; }
        }
    }
}

// ------------------------------------------------------------------------------------ pose

static void quaternion(const Mat34 *m, float q[4]) {
    double a = m->m[0][0], e = m->m[1][1], i = m->m[2][2], t = a + e + i, w, x, y, z, s;
    if (t > 0) { s = sqrt(t + 1) * 2; w = s / 4; x = (m->m[2][1] - m->m[1][2]) / s; y = (m->m[0][2] - m->m[2][0]) / s; z = (m->m[1][0] - m->m[0][1]) / s; }
    else if (a > e && a > i) { s = sqrt(1 + a - e - i) * 2; w = (m->m[2][1] - m->m[1][2]) / s; x = s / 4; y = (m->m[0][1] + m->m[1][0]) / s; z = (m->m[0][2] + m->m[2][0]) / s; }
    else if (e > i) { s = sqrt(1 + e - a - i) * 2; w = (m->m[0][2] - m->m[2][0]) / s; x = (m->m[0][1] + m->m[1][0]) / s; y = s / 4; z = (m->m[1][2] + m->m[2][1]) / s; }
    else { s = sqrt(1 + i - a - e) * 2; w = (m->m[1][0] - m->m[0][1]) / s; x = (m->m[0][2] + m->m[2][0]) / s; y = (m->m[1][2] + m->m[2][1]) / s; z = s / 4; }
    q[0] = (float)w; q[1] = (float)x; q[2] = (float)y; q[3] = (float)z;
}

int main(int argc, char **argv) {
    const char *path = argc > 1 ? argv[1] : "/dev/shm/streamframe_pose";
    // A frame shows where the head will be when it lights up, a little after it is handed over. So ask for
    // that moment, as the compositor does, and stamp the answer with it: the encoder then only looks it up.
    double ahead = argc > 2 ? fmin(.05, fmax(0, atof(argv[2]) / 1e3)) : 0;
    if (argc != 3 + 2 * 13) { fprintf(stderr, "usage: sfpose FILE AHEAD_MS, then for each eye LEFT RIGHT TOP BOTTOM and nine numbers of its rotation\n"); return 2; }
    const char *libs[] = {getenv("STREAMFRAME_OPENVR"), "/opt/steamvr/bin/linuxarm64/libopenvr_api.so", "libopenvr_api.so"};
    void *lib = NULL;
    for (int i = 0; i < 3 && !lib; ++i) if (libs[i] && *libs[i]) lib = dlopen(libs[i], RTLD_NOW | RTLD_LOCAL);
    if (!lib) { fprintf(stderr, "sfpose: no OpenVR library here\n"); return 3; }
    intptr_t (*init)(int *, int) = (intptr_t (*)(int *, int))dlsym(lib, "VR_InitInternal");
    void (*done)(void) = (void (*)(void))dlsym(lib, "VR_ShutdownInternal");
    intptr_t (*get)(const char *, int *) = (intptr_t (*)(const char *, int *))dlsym(lib, "VR_GetGenericInterface");
    if (!init || !done || !get) { fprintf(stderr, "sfpose: not an OpenVR library\n"); return 3; }

    struct sigaction sa = {.sa_handler = on_signal};
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    int err = 0;
    init(&err, APP_BACKGROUND);                                        // fails, and starts nothing, when SteamVR is not up
    if (err) { fprintf(stderr, "sfpose: SteamVR did not answer (%d)\n", err); return 4; }
    g_sys = (const System *)get(IVRSYSTEM, &err);
    if (err || !g_sys) { fprintf(stderr, "sfpose: this SteamVR has no %s\n", IVRSYSTEM); done(); return 5; }

    char tmp[256];
    snprintf(tmp, sizeof tmp, "%s.new", path);
    unlink(tmp);
    int fd = open(tmp, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    PoseFile *f = MAP_FAILED;
    if (fd >= 0 && !ftruncate(fd, sizeof *f)) f = mmap(NULL, sizeof *f, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (fd >= 0) close(fd);
    if (f == MAP_FAILED) { perror("sfpose: cannot write the pose file"); done(); return 6; }
    for (int eye = 0; eye < 2; ++eye) {
        char **a = argv + 3 + eye * 13;
        for (int i = 0; i < 4; ++i) f->raw[eye][i] = strtof(a[i], NULL);
        for (int i = 0; i < 9; ++i) f->turn[eye][i] = strtof(a[4 + i], NULL);
        ask_lens(eye, f->raw[eye]);
        invert_lens(&f->lens[eye]);
    }
    if (g_stop) { unlink(tmp); done(); return 0; }
    f->size = sizeof *f;
    __atomic_store_n(&f->magic, POSE_MAGIC, __ATOMIC_RELEASE);
    if (rename(tmp, path)) { perror("sfpose: rename"); unlink(tmp); done(); return 6; }

    int rc = 0;
    uint64_t n = 0, next = now_ns(), looked = 0;
    while (!g_stop) {
        static Pose p[MAX_DEVICES];
        uint64_t t = now_ns();
        // the standing universe: its floor is level
        g_sys->GetDeviceToAbsoluteTrackingPose(UNIVERSE_STANDING, (float)ahead, p, 1);
        if (p[0].valid) {
            PoseSample *s = &f->ring[n % POSE_N];
            __atomic_store_n(&s->t_ns, 0, __ATOMIC_RELEASE);           // being written
            __atomic_thread_fence(__ATOMIC_SEQ_CST);
            quaternion(&p[0].pose, s->q);
            __atomic_store_n(&s->t_ns, t + (uint64_t)(ahead * 1e9), __ATOMIC_RELEASE);
            __atomic_store_n(&f->count, ++n, __ATOMIC_RELEASE);
        }
        if (t - looked > 500000000ull) {                               // twice a second is enough for these
            looked = t;
            f->activity = g_sys->GetTrackedDeviceActivityLevel(0);
            f->beat_ns = t;
            // SteamVR shutting down asks its clients first; one that stays would hold it up
            Event e;
            while (g_sys->PollNextEvent(&e, sizeof e)) if (e.type == EVENT_QUIT) { g_sys->AcknowledgeQuit_Exiting(); g_stop = 1; rc = 7; }
        }
        next += 2000000;                                               // 500 Hz, about what the tracking delivers
        if (next < t) next = t;
        struct timespec at = {(time_t)(next / 1000000000ull), (long)(next % 1000000000ull)};
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &at, NULL);
    }
    unlink(path);
    munmap(f, sizeof *f);
    done();
    return rc;
}
