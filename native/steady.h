// steady.h — where a calm camera would look, and which place on the panel each of its pixels comes from.
//
// Plain functions without I/O except the read-only pose file, so native/test_steady.c can check them on
// any machine. Room axes as in OpenVR: x right, y up, -z forward. Picture axes: x right, y down.
#ifndef STEADY_H
#define STEADY_H
#include <fcntl.h>
#include <math.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include "sfpose.h"

#define DEG (M_PI / 180)
#define LIMIT (13 * DEG)              // how far the calm view may leave the head, where the lens shows that much
#define LIMIT_ROLL (30 * DEG)         // how far the tilt may lag behind where it should be
#define DRIFT_HZ .35
#define JUMP (25 * DEG)               // more than this from one frame to the next is no movement of a head
#define RIM .91                       // SteamVR draws a disc on the square panel; its radius, for half a panel

// ------------------------------------------------------------------------------- pose file

typedef struct { const PoseFile *f; ino_t inode; } PoseMap;

static inline int pose_open(PoseMap *m, const char *path) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    const PoseFile *f = MAP_FAILED;
    if (!fstat(fd, &st) && st.st_size == sizeof *f) f = mmap(NULL, sizeof *f, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (f == MAP_FAILED) return 0;
    if (__atomic_load_n(&f->magic, __ATOMIC_ACQUIRE) != POSE_MAGIC || f->size != sizeof *f) { munmap((void *)f, sizeof *f); return 0; }
    if (m->f) munmap((void *)m->f, sizeof *f);
    m->f = f; m->inode = st.st_ino;
    return 1;
}

static void quat_mix(const float a[4], const float b[4], double k, double out[4]) {
    double dot = 0, len = 0;
    for (int i = 0; i < 4; ++i) dot += (double)a[i] * b[i];
    for (int i = 0; i < 4; ++i) { out[i] = a[i] + k * ((dot < 0 ? -b[i] : b[i]) - a[i]); len += out[i] * out[i]; }
    len = sqrt(len);
    for (int i = 0; i < 4; ++i) out[i] /= len;                              // NaN if there was nothing: see steady_view
}

// Orientation at time t. A little past the newest sample the last movement is carried on; 0 = nothing usable.
static int pose_at(const PoseMap *m, uint64_t t, double q[4]) {
    if (!m->f) return 0;
    uint64_t n = __atomic_load_n(&m->f->count, __ATOMIC_ACQUIRE);
    PoseSample b = {0, {0}}, a = {0, {0}};
    for (uint64_t k = 1; k < POSE_N && k <= n; ++k) {
        PoseSample s = m->f->ring[(n - k) % POSE_N];
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (!s.t_ns || __atomic_load_n(&m->f->ring[(n - k) % POSE_N].t_ns, __ATOMIC_ACQUIRE) != s.t_ns) continue;
        if (!b.t_ns) { b = s; if (t > s.t_ns + 60000000ull) return 0; continue; }       // the source has stopped
        if (b.t_ns <= t && b.t_ns - s.t_ns < 6000000ull) continue;                      // a longer base for carrying on
        a = s;
        if (a.t_ns <= t) break;
        b = s; a.t_ns = 0;
    }
    if (!a.t_ns || !b.t_ns || a.t_ns >= b.t_ns) return 0;
    double k = ((double)t - (double)a.t_ns) / ((double)b.t_ns - (double)a.t_ns), most = 1 + 25e6 / ((double)b.t_ns - (double)a.t_ns);
    quat_mix(a.q, b.q, k > most ? most : k < 0 ? 0 : k, q);
    return 1;
}

// ------------------------------------------------------------------------------- rotations

typedef struct { double m[3][3]; } Rot;

static Rot rot_quat(const double q[4]) {
    double w = q[0], x = q[1], y = q[2], z = q[3];
    return (Rot){{{1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)},
                  {2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)},
                  {2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)}}};
}
static Rot rot_mul(Rot a, Rot b) {
    Rot r;
    for (int i = 0; i < 3; ++i) for (int j = 0; j < 3; ++j)
        r.m[i][j] = a.m[i][0] * b.m[0][j] + a.m[i][1] * b.m[1][j] + a.m[i][2] * b.m[2][j];
    return r;
}
static Rot rot_back(Rot a) { Rot r; for (int i = 0; i < 3; ++i) for (int j = 0; j < 3; ++j) r.m[i][j] = a.m[j][i]; return r; }
// Turn left by yaw, look up by pitch, tilt counter-clockwise by roll.
static Rot rot_angles(double yaw, double pitch, double roll) {
    double cy = cos(yaw), sy = sin(yaw), cp = cos(pitch), sp = sin(pitch), cr = cos(roll), sr = sin(roll);
    Rot y = {{{cy, 0, sy}, {0, 1, 0}, {-sy, 0, cy}}}, p = {{{1, 0, 0}, {0, cp, -sp}, {0, sp, cp}}}, r = {{{cr, -sr, 0}, {sr, cr, 0}, {0, 0, 1}}};
    return rot_mul(rot_mul(y, p), r);
}
static void angles_of(Rot r, double *yaw, double *pitch, double *roll) {
    *pitch = asin(fmin(1, fmax(-1, -r.m[1][2])));
    *yaw = atan2(r.m[0][2], r.m[2][2]);
    *roll = atan2(r.m[1][0], r.m[1][1]);
}

// ---------------------------------------------------------------------------- view -> panel

// Direction in head axes -> place on this eye's panel, 0..1. Outside of what an application draws for it: 0.
static int lens_place(const PoseFile *f, int eye, double hx, double hy, double hz, float *u, float *v) {
    const float *raw = f->raw[eye], *e = f->turn[eye];
    double x = e[0] * hx + e[3] * hy + e[6] * hz, y = e[1] * hx + e[4] * hy + e[7] * hz, z = e[2] * hx + e[5] * hy + e[8] * hz;
    if (z > -.05) return 0;
    double tx = x / -z, ty = -y / -z;
    if (tx < raw[0] || tx > raw[1] || ty < raw[2] || ty > raw[3]) return 0;
    double gx = (tx / LENS_SPAN + 1) / 2 * (LENS_N - 1), gy = (ty / LENS_SPAN + 1) / 2 * (LENS_N - 1);
    int i = (int)gx, j = (int)gy;
    if (i < 0 || j < 0 || i >= LENS_N - 1 || j >= LENS_N - 1) return 0;
    double a = gx - i, b = gy - j;
    const float (*g)[LENS_N][2] = f->lens[eye].uv;
    for (int k = 0; k < 2; ++k)
        *(k ? v : u) = (float)((g[j][i][k] * (1 - a) + g[j][i + 1][k] * a) * (1 - b) + (g[j + 1][i][k] * (1 - a) + g[j + 1][i + 1][k] * a) * b);
    return 1;
}

typedef struct { const PoseFile *f; int eye, w, h; double tan_half; } Flat;      // a flat picture; tangent of half its width

// Pixel of the flat picture -> place on the panel. r: from the picture's axes to the head's.
static int view_place(const Flat *p, Rot r, double px, double py, float *u, float *v) {
    double x = (2 * px / p->w - 1) * p->tan_half, y = -(2 * py / p->h - 1) * p->tan_half * p->h / p->w, z = -1;
    return lens_place(p->f, p->eye, r.m[0][0] * x + r.m[0][1] * y + r.m[0][2] * z,
                      r.m[1][0] * x + r.m[1][1] * y + r.m[1][2] * z, r.m[2][0] * x + r.m[2][1] * y + r.m[2][2] * z, u, v);
}

// Does the lens show all of the picture? What it shows is a rounded shape without dents, so the rim's corners
// and middles decide.
static int view_fits(const Flat *p, Rot r) {
    float u, v;
    for (int k = 0; k < 9; ++k) if (!view_place(p, r, p->w * (k % 3) / 2., p->h * (k / 3) / 2., &u, &v) || hypot(u - .5f, v - .5f) > RIM / 2) return 0;
    return 1;
}

// How far the picture can move away from `aim` to one side: 0 left, 1 right, 2 up, 3 down.
static double room_for(const Flat *p, Rot aim, int side) {
    double a = 0, step = (side & 1 ? -1 : 1) * .25 * DEG;
    while (fabs(a) < LIMIT && view_fits(p, rot_mul(aim, side < 2 ? rot_angles(a + step, 0, 0) : rot_angles(0, a + step, 0)))) a += step;
    return fmax(fabs(a), 1 * DEG);
}

// ------------------------------------------------------------------------------ calm camera

typedef struct { double pos, vel, drift, was; } Spring;   // drift: how fast the head turns, trembling left out
typedef struct { int started, level; double hz; Flat flat; Rot aim; double room[4]; uint64_t t; Spring yaw, pitch, roll; } Steady;

static Steady steady_new(Flat flat, double hz, int level) {
    Steady s = {.hz = hz, .level = level, .flat = flat, .aim = rot_angles(0, 0, 0)};
    for (int i = 0; i < 4; ++i) s.room[i] = room_for(&flat, s.aim, i);
    if (hz <= 0) return s;
    // The panels point outwards and down, so a wide picture straight ahead has next to no room on one side.
    // Aim it a few degrees that way, which nobody sees, and it can sway both ways alike.
    s.aim = rot_angles((s.room[0] - s.room[1]) / 2, (s.room[2] - s.room[3]) / 2, 0);
    for (int i = 0; i < 4; ++i) s.room[i] = room_for(&flat, s.aim, i);
    return s;
}

static double wrap(double a) { return remainder(a, 2 * M_PI); }      // no loop: it has to end for any number

// A critically damped spring that gets stiffer the further it is behind: a tremble stays inside its soft
// middle, a real turn of the head pulls it along. It is damped against the drift instead of against
// standing still, so in a steady turn it moves with the head and does not hang at the limit. `ahead` and
// `behind`: how far it may be off either way.
static void follow(Spring *s, double target, double hz, double ahead, double behind, double dt) {
    int steps = (int)ceil(dt / .004);
    double speed = fmax(-6, fmin(6, wrap(target - s->was) / dt));
    s->drift += (speed - s->drift) * (1 - exp(-dt * 2 * M_PI * DRIFT_HZ));
    s->was = target;
    for (int i = 0; i < steps; ++i) {
        double h = dt / steps, err = wrap(target - s->pos), x = fmax(-1, fmin(1, err / (err < 0 ? ahead : behind)));
        // a step this long can only take so much stiffness before the spring swings itself up
        double w = fmin(.4 / h, 2 * M_PI * hz * (1 + 6 * x * x));
        s->vel = fmax(-20, fmin(20, s->vel + (w * w * err + 2 * w * (s->drift - s->vel)) * h));
        s->pos = wrap(s->pos + s->vel * h);
    }
    double err = wrap(target - s->pos);
    if (err < -ahead) s->pos = wrap(target + ahead);
    if (err > behind) s->pos = wrap(target - behind);
}

// Calm view for the head orientation q at time t, as a rotation from the view's axes to the head's.
static Rot steady_view(Steady *s, const double q[4], uint64_t t) {
    if (!isfinite(q[0] + q[1] + q[2] + q[3])) { s->started = 0; return rot_angles(0, 0, 0); }
    Rot head = rot_quat(q);
    double yaw, pitch, roll;
    angles_of(rot_mul(head, s->aim), &yaw, &pitch, &roll);
    double dt = (double)(int64_t)(t - s->t) / 1e9;
    // Looking straight up or down, "level" means nothing and yaw spins: give in to the head there
    double poles = fmin(1, fmax(0, (80 * DEG - fabs(pitch)) / (20 * DEG)));
    // Upside down it means nothing either: 179 degrees one way is 179 the other, and the picture would flip.
    // Lying on the side is not that, it is levelled like any other tilt
    double level = s->level ? poles * fmin(1, fmax(0, (165 * DEG - fabs(roll)) / (35 * DEG))) : 0;
    double upright = roll * (1 - level);
    // The headset was picked up, or tracking found itself again somewhere else: nothing to be calm about
    int jumped = fabs(wrap(yaw - s->yaw.was)) * poles > JUMP || fabs(pitch - s->pitch.was) > JUMP;
    if (!s->started || jumped || dt < 0 || dt > .5 || s->hz <= 0) {
        s->yaw = (Spring){yaw, 0, 0, yaw}; s->pitch = (Spring){pitch, 0, 0, pitch}; s->roll = (Spring){upright, 0, 0, upright};
        s->started = 1;
    } else if (dt > 0) {
        double hz = s->hz / fmax(.05, poles);
        follow(&s->yaw, yaw, hz, s->room[0], s->room[1], dt);
        follow(&s->pitch, pitch, hz, s->room[2], s->room[3], dt);
        follow(&s->roll, upright, hz, LIMIT_ROLL, LIMIT_ROLL, dt);
    }
    s->t = t;
    double tilt = wrap(s->roll.pos - roll);
    // Off to the side, up and tilted at once can be more than the lens has: then go back towards where the
    // head looks, as little as it takes, and the tilt last
    Rot to_head = rot_back(head), view = {{{0}}};
    double y = s->hz > 0 ? wrap(s->yaw.pos - yaw) : 0, p = s->hz > 0 ? wrap(s->pitch.pos - pitch) : 0;
#define VIEW(k, lean) rot_mul(to_head, rot_angles(yaw + y * (k), pitch + p * (k), roll + tilt * (lean)))
    view = VIEW(1, 1);
    if (!view_fits(&s->flat, view)) {
        int straight = view_fits(&s->flat, VIEW(0, 1));                  // is going back enough?
        double in = 0, out = 1;
        for (int i = 0; i < 10; ++i) {
            double mid = (in + out) / 2;
            if (view_fits(&s->flat, straight ? VIEW(mid, 1) : VIEW(0, mid))) in = mid; else out = mid;
        }
        view = straight ? VIEW(in, 1) : VIEW(0, in);
        y *= straight ? in : 0; p *= straight ? in : 0;
    }
#undef VIEW
    if (s->hz > 0) { s->yaw.pos = wrap(yaw + y); s->pitch.pos = pitch + p; }
    return view;
}
#endif
