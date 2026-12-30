// sfcode — shows a pairing code in front of whoever wears the headset.
//
//     sfcode SECONDS            shows it, and leaves after that time or on SIGTERM
//     sfcode --draw FILE.ppm    draws the same picture into a file, without SteamVR
//
// The code and who asks for it come as two lines on the standard input: arguments are there for everybody to read.
// It prints "shown" once SteamVR has taken the picture. What is shown in the headset is also in the stream,
// so the daemon stops the capture before it starts this and until it has left (server/pairing.py).
//
// It is a client of SteamVR and must be asked to stop, never killed: see openvr_min.h.
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "openvr_min.h"

#define IVROVERLAY "FnTable:IVROverlay_029"
#define W 1024
#define H 448
static uint8_t g_px[H][W][4];

// Columns of 5x7 letters, lowest bit on top: space, '-', '.', ':', 0-9, A-Z.
static const char g_chars[] = " -.:0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ";
static const uint8_t g_font[][5] = {
    {0, 0, 0, 0, 0}, {0x08, 0x08, 0x08, 0x08, 0x08}, {0, 0x60, 0x60, 0, 0}, {0, 0x36, 0x36, 0, 0},
    {0x3E, 0x51, 0x49, 0x45, 0x3E}, {0x00, 0x42, 0x7F, 0x40, 0x00}, {0x42, 0x61, 0x51, 0x49, 0x46}, {0x21, 0x41, 0x45, 0x4B, 0x31},
    {0x18, 0x14, 0x12, 0x7F, 0x10}, {0x27, 0x45, 0x45, 0x45, 0x39}, {0x3C, 0x4A, 0x49, 0x49, 0x30}, {0x01, 0x71, 0x09, 0x05, 0x03},
    {0x36, 0x49, 0x49, 0x49, 0x36}, {0x06, 0x49, 0x49, 0x29, 0x1E},
    {0x7E, 0x11, 0x11, 0x11, 0x7E}, {0x7F, 0x49, 0x49, 0x49, 0x36}, {0x3E, 0x41, 0x41, 0x41, 0x22}, {0x7F, 0x41, 0x41, 0x22, 0x1C},
    {0x7F, 0x49, 0x49, 0x49, 0x41}, {0x7F, 0x09, 0x09, 0x09, 0x01}, {0x3E, 0x41, 0x49, 0x49, 0x7A}, {0x7F, 0x08, 0x08, 0x08, 0x7F},
    {0x00, 0x41, 0x7F, 0x41, 0x00}, {0x20, 0x40, 0x41, 0x3F, 0x01}, {0x7F, 0x08, 0x14, 0x22, 0x41}, {0x7F, 0x40, 0x40, 0x40, 0x40},
    {0x7F, 0x02, 0x0C, 0x02, 0x7F}, {0x7F, 0x04, 0x08, 0x10, 0x7F}, {0x3E, 0x41, 0x41, 0x41, 0x3E}, {0x7F, 0x09, 0x09, 0x09, 0x06},
    {0x3E, 0x41, 0x51, 0x21, 0x5E}, {0x7F, 0x09, 0x19, 0x29, 0x46}, {0x46, 0x49, 0x49, 0x49, 0x31}, {0x01, 0x01, 0x7F, 0x01, 0x01},
    {0x3F, 0x40, 0x40, 0x40, 0x3F}, {0x1F, 0x20, 0x40, 0x20, 0x1F}, {0x3F, 0x40, 0x38, 0x40, 0x3F}, {0x63, 0x14, 0x08, 0x14, 0x63},
    {0x07, 0x08, 0x70, 0x08, 0x07}, {0x61, 0x51, 0x49, 0x45, 0x43}};

// One centred line; `dot` is the size of a font pixel. Too long: smaller dots, then cut off.
static void line_of(const char *text, int y, int dot, uint32_t rgb) {
    int n = (int)strlen(text);
    while (dot > 3 && n * 6 * dot > W - 80) dot--;
    if (n * 6 * dot > W - 80) n = (W - 80) / (6 * dot);
    int x0 = (W - (n * 6 - 1) * dot) / 2;
    for (int i = 0; i < n; ++i) {
        char c = text[i] >= 'a' && text[i] <= 'z' ? (char)(text[i] - 32) : text[i];
        const char *at = c ? strchr(g_chars, c) : NULL;
        const uint8_t *glyph = g_font[at ? at - g_chars : 0];
        for (int col = 0; col < 5; ++col) for (int row = 0; row < 7; ++row) if (glyph[col] >> row & 1)
            for (int b = 0; b < dot; ++b) for (int a = 0; a < dot; ++a) {
                int px = x0 + (i * 6 + col) * dot + a, py = y + row * dot + b;
                if (px < 0 || py < 0 || px >= W || py >= H) continue;
                for (int k = 0; k < 3; ++k) g_px[py][px][k] = (uint8_t)(rgb >> (16 - 8 * k));
            }
    }
}

static void draw(const char *code, const char *who) {
    const int r = 40;
    for (int y = 0; y < H; ++y) for (int x = 0; x < W; ++x) {
        int dx = x < r ? r - x : x >= W - r ? x - (W - r - 1) : 0, dy = y < r ? r - y : y >= H - r ? y - (H - r - 1) : 0;
        int in = dx * dx + dy * dy <= r * r;
        uint8_t c[4] = {14, 18, 22, in ? 245 : 0};
        memcpy(g_px[y][x], c, 4);
    }
    char spaced[32];
    if (strlen(code) == 6) snprintf(spaced, sizeof spaced, "%.3s %.3s", code, code + 3);
    else snprintf(spaced, sizeof spaced, "%.30s", code);
    line_of("STREAM FRAME - PAIRING CODE", 44, 5, 0x7FE3BB);
    line_of(spaced, 128, 20, 0xFFFFFF);
    line_of(who, 316, 5, 0xE6E8EE);
    line_of("WANTS CONTROL - KEEP THE CODE IF UNEXPECTED", 378, 3, 0x9AA0AC);
}

typedef struct {
    void *unused0;
    int (*CreateOverlay)(const char *, const char *, uint64_t *);
    void *unused2;
    int (*DestroyOverlay)(uint64_t);
    void *unused4to19[16];
    int (*SetOverlaySortOrder)(uint64_t, uint32_t);
    void *unused21;
    int (*SetOverlayWidthInMeters)(uint64_t, float);
    void *unused23to34[12];
    int (*SetOverlayTransformTrackedDeviceRelative)(uint64_t, uint32_t, Mat34 *);
    void *unused36to42[7];
    int (*ShowOverlay)(uint64_t);
    void *unused44to62[19];
    int (*SetOverlayRaw)(uint64_t, void *, uint32_t, uint32_t, uint32_t);
} Overlay;

int main(int argc, char **argv) {
    const int to_file = argc == 3 && !strcmp(argv[1], "--draw");
    char code[32] = "", who[128] = "";
    if ((argc != 2 && !to_file) || !fgets(code, sizeof code, stdin) || !fgets(who, sizeof who, stdin)) {
        fprintf(stderr, "usage: printf 'CODE\\nWHO\\n' | sfcode SECONDS\n");
        return 2;
    }
    code[strcspn(code, "\n")] = who[strcspn(who, "\n")] = 0;
    draw(code, who);
    if (to_file) {
        FILE *f = fopen(argv[2], "wb");
        if (!f) { perror(argv[2]); return 6; }
        fprintf(f, "P6 %d %d 255\n", W, H);
        for (int i = 0; i < W * H; ++i) fwrite(g_px[i / W][i % W], 1, 3, f);
        return fclose(f) ? 6 : 0;
    }
    const int seconds = atoi(argv[1]);
    int rc = vr_open(APP_OVERLAY, "sfcode");
    if (rc) return rc;
    const System *sys = vr_table(IVRSYSTEM);
    const Overlay *vr = vr_table(IVROVERLAY);
    if (!sys || !vr) { fprintf(stderr, "sfcode: this SteamVR has no %s\n", IVROVERLAY); vr_close(); return 5; }

    uint64_t it = 0;
    Mat34 ahead = {{{1, 0, 0, 0}, {0, 1, 0, -.05f}, {0, 0, 1, -1.1f}}};           // fixed to the head, 1.1 m away
    int err = vr->CreateOverlay("streamframe.pairing", "Stream Frame pairing", &it);
    if (!err) err = vr->SetOverlayRaw(it, g_px, W, H, 4);
    if (!err) err = vr->SetOverlayWidthInMeters(it, .55f);
    if (!err) err = vr->SetOverlayTransformTrackedDeviceRelative(it, 0, &ahead);
    if (!err) err = vr->SetOverlaySortOrder(it, 1000);
    if (g_stop) { vr->DestroyOverlay(it); vr_close(); return 0; }               // given up before anybody saw it
    if (!err) err = vr->ShowOverlay(it);
    if (err) { fprintf(stderr, "sfcode: SteamVR did not take the picture (%d)\n", err); rc = 6; }
    else {
        puts("shown");
        fflush(stdout);
        struct timespec now, end;
        clock_gettime(CLOCK_MONOTONIC, &end);
        end.tv_sec += seconds;
        do {
            const struct timespec nap = {0, 50000000};
            nanosleep(&nap, NULL);
            if (vr_quitting(sys)) { g_stop = 1; rc = 7; }
            if (vr_orphan()) g_stop = 1;
            clock_gettime(CLOCK_MONOTONIC, &now);
        } while (!g_stop && now.tv_sec < end.tv_sec);
    }
    if (it) vr->DestroyOverlay(it);
    vr_close();
    return rc;
}
