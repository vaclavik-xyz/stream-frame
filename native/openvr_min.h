// openvr_min.h — the little that our clients of SteamVR share: finding the library, connecting, leaving.
//
// A client must be ended with SIGTERM and given time. It shares locks with SteamVR's server, and one that is
// killed while it holds such a lock can take SteamVR down with it. So nobody kills it (KillMode=process in
// systemd/streamframe.service), and it leaves by itself when whoever started it is gone. The library is loaded at run time, so this
// builds anywhere and does without it where there is none.
#ifndef OPENVR_MIN_H
#define OPENVR_MIN_H
#include <dlfcn.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

// The part of openvr_capi.h this program needs. Function tables only ever change together with their
// version string, so asking for exactly this one is safe on every SteamVR that has it.
#define IVRSYSTEM "FnTable:IVRSystem_026"
#define MAX_DEVICES 64
enum { APP_OVERLAY = 2, APP_BACKGROUND = 3, UNIVERSE_STANDING = 1, EVENT_QUIT = 700 };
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

// Call before anything slow; afterwards `vr_orphan` tells whether the parent is still the same.
static pid_t g_parent;
static int vr_orphan(void) { return g_parent && getppid() != g_parent; }

static void (*vr_close)(void);
static intptr_t (*vr_get)(const char *, int *);

// 0, or the exit code that says why not: 3 no library, 4 SteamVR is not up.
static int vr_open(int kind, const char *who) {
    g_parent = getppid();
    const char *libs[] = {getenv("STREAMFRAME_OPENVR"), "/opt/steamvr/bin/linuxarm64/libopenvr_api.so", "libopenvr_api.so"};
    void *lib = NULL;
    for (int i = 0; i < 3 && !lib; ++i) if (libs[i] && *libs[i]) lib = dlopen(libs[i], RTLD_NOW | RTLD_LOCAL);
    if (!lib) { fprintf(stderr, "%s: no OpenVR library here\n", who); return 3; }
    intptr_t (*init)(int *, int) = (intptr_t (*)(int *, int))dlsym(lib, "VR_InitInternal");
    vr_close = (void (*)(void))dlsym(lib, "VR_ShutdownInternal");
    vr_get = (intptr_t (*)(const char *, int *))dlsym(lib, "VR_GetGenericInterface");
    if (!init || !vr_close || !vr_get) { fprintf(stderr, "%s: not an OpenVR library\n", who); return 3; }
    struct sigaction sa = {.sa_handler = on_signal};
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    int err = 0;
    init(&err, kind);                                                  // fails, and starts nothing, when SteamVR is not up
    if (err) { fprintf(stderr, "%s: SteamVR did not answer (%d)\n", who, err); return 4; }
    return 0;
}

static const void *vr_table(const char *version) {
    int err = 0;
    const void *table = (const void *)vr_get(version, &err);
    return err ? NULL : table;
}

// SteamVR shutting down asks its clients first; one that stays would hold it up. True = leave.
static int vr_quitting(const System *sys) {
    Event e;
    int quit = 0;
    while (sys->PollNextEvent(&e, sizeof e)) if (e.type == EVENT_QUIT) { sys->AcknowledgeQuit_Exiting(); quit = 1; }
    return quit;
}
#endif
