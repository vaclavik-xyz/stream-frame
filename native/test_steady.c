/* Checks native/steady.h against a lens and a head whose every movement is known. No SteamVR, no GPU.
   make steady-test && build/test_steady */
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#include "steady.h"

static int failed;
#define OK(c, ...) do { if (!(c)) { failed++; printf("FAILED line %d: ", __LINE__); printf(__VA_ARGS__); puts(""); } } while (0)

#define EDGE 1.75                     /* tangent of the lens edge, 60 degrees */
static PoseFile F;

/* an f-theta lens, like the real one: equal angles, equal distances on the panel */
static void lens(void) {
    F.magic = POSE_MAGIC; F.size = sizeof F;
    for (int e = 0; e < 2; ++e) {
        /* mounted askew, as in the headset: 5 degrees down and outwards, rolled by 11 */
        Rot m = rot_angles(e ? -5 * DEG : 5 * DEG, -5 * DEG, e ? 11 * DEG : -11 * DEG);
        for (int i = 0; i < 9; ++i) F.turn[e][i] = (float)m.m[i / 3][i % 3];
        F.raw[e][0] = F.raw[e][2] = -EDGE; F.raw[e][1] = F.raw[e][3] = EDGE;
        for (int j = 0; j < LENS_N; ++j) for (int i = 0; i < LENS_N; ++i) {
            double x = LENS_SPAN * (2. * i / (LENS_N - 1) - 1), y = LENS_SPAN * (2. * j / (LENS_N - 1) - 1), r = hypot(x, y);
            double k = r > 1e-9 ? atan(r) / r / (120 * DEG) : 1 / (120 * DEG);
            F.lens[e].uv[j][i][0] = (float)(.5 + x * k); F.lens[e].uv[j][i][1] = (float)(.5 + y * k);
        }
    }
}

static void quat_of(Rot r, double q[4]) {
    double w = sqrt(fmax(0, 1 + r.m[0][0] + r.m[1][1] + r.m[2][2])) / 2;
    q[0] = w; q[1] = (r.m[2][1] - r.m[1][2]) / (4 * w); q[2] = (r.m[0][2] - r.m[2][0]) / (4 * w); q[3] = (r.m[1][0] - r.m[0][1]) / (4 * w);
}

/* where a fixed direction in the room appears in the calm view, in pixels; 0 = behind */
static int seen(Rot head, Rot view, const double d[3], int w, int h, double t, double *px, double *py) {
    Rot b = rot_back(rot_mul(head, view));
    double c[3];
    for (int i = 0; i < 3; ++i) c[i] = b.m[i][0] * d[0] + b.m[i][1] * d[1] + b.m[i][2] * d[2];
    if (c[2] > -.05) return 0;
    *px = (c[0] / -c[2] / t + 1) * w / 2; *py = (-c[1] / -c[2] / (t * h / w) + 1) * h / 2;
    return 1;
}

static double turned(Rot a, Rot b) {
    Rot r = rot_mul(rot_back(a), b);
    return acos(fmax(-1, fmin(1, (r.m[0][0] + r.m[1][1] + r.m[2][2] - 1) / 2)));
}

static double spread(double hz, double shake, double turn, double *lag) {
    Steady s = steady_new((Flat){&F, 0, 1920, 1080, tan(40 * DEG)}, hz, 1);
    double aim, up_, roll_;
    angles_of(s.aim, &aim, &up_, &roll_);
    double tan_half = tan(40 * DEG), sum = 0, sum2 = 0, last = 0, d[3] = {0, 0, -1}; int n = 0;
    *lag = 0;
    for (int i = 0; i < 900; ++i) {
        double t = i / 90., yaw = turn * t + shake * sin(2 * M_PI * 3.1 * t), pitch = shake * sin(2 * M_PI * 4.3 * t + 1), q[4];
        Rot head = rot_angles(yaw, pitch, shake * sin(2 * M_PI * 2.7 * t));
        quat_of(head, q);
        Rot v = steady_view(&s, q, (uint64_t)(t * 1e9) + 1);
        double px, py, y, p, r;
        d[0] = -sin(turn * t); d[2] = -cos(turn * t);                /* a point that moves along with the turn */
        OK(seen(head, v, d, 1920, 1080, tan_half, &px, &py), "lost the point");
        if (i > 300) { double step = hypot(px - last, 0); (void)step; sum += px; sum2 += px * px; n++; }
        last = px;
        angles_of(rot_mul(head, v), &y, &p, &r);
        if (i > 300) *lag = fmax(*lag, fabs(wrap(y - turn * t - aim)));
        float u, w2;
        for (int k = 0; k < 4; ++k)
            OK(view_place(&s.flat, v, k & 1 ? 1919.5 : .5, k & 2 ? 1079.5 : .5, &u, &w2) && hypot(u - .5, w2 - .5) <= RIM / 2 + 1e-3, "corner %d outside the lens at %.2f s", k, t);
        /* sfenc's grid ends below the picture, 1080 being no multiple of 16. It needs a place there too, or
           the last lines of the picture go black */
        for (int k = 0; k <= 1920; k += 16) OK(view_place(&s.flat, v, k, 1088, &u, &w2), "no place below the picture at %d, %.2f s", k, t);
    }
    return sqrt(fmax(0, sum2 / n - sum / n * sum / n));
}

int main(void) {
    lens();
    const Flat flat = {&F, 0, 1920, 1080, tan(40 * DEG)};
    /* rotations: there and back, and which way is which */
    double y, p, r, q[4];
    angles_of(rot_angles(.7, -.3, .2), &y, &p, &r);
    OK(fabs(y - .7) + fabs(p + .3) + fabs(r - .2) < 1e-9, "angles do not come back: %f %f %f", y, p, r);
    Rot left = rot_angles(.5, 0, 0), up = rot_angles(0, .5, 0);
    OK(-left.m[0][2] < 0 && -up.m[1][2] > 0, "left or up is the wrong way");

    /* what the calm view shows at a pixel is what the head's lens shows of the same direction */
    quat_of(rot_angles(.3, .2, .25), q);
    Rot head = rot_quat(q), view = rot_mul(rot_back(head), rot_angles(.36, .1, 0));
    for (int i = 0; i < 40; ++i) {
        double a = .36 + (i % 8 - 3.5) * .15, b = .1 + (i / 8 - 2) * .15, px, py, d[3] = {-sin(a) * cos(b), sin(b), -cos(a) * cos(b)}, h[3];
        float u0 = 0, v0 = 0, u1 = 0, v1 = 0;
        OK(seen(head, view, d, 1920, 1080, tan(40 * DEG), &px, &py), "not in front");
        Rot back = rot_back(head);
        for (int k = 0; k < 3; ++k) h[k] = back.m[k][0] * d[0] + back.m[k][1] * d[1] + back.m[k][2] * d[2];
        int in0 = lens_place(&F, 0, h[0], h[1], h[2], &u0, &v0), in1 = view_place(&flat, view, px, py, &u1, &v1);
        OK(in0 == in1 && (!in0 || hypot(u0 - u1, v0 - v1) < 2e-4), "pixel %.0f,%.0f comes from %.4f,%.4f instead of %.4f,%.4f", px, py, u1, v1, u0, v0);
    }

    /* a tremble of 1.5 degrees, standing still and in a turn */
    double lag, raw = spread(0, 1.5 * DEG, 0, &lag), calm = spread(.35, 1.5 * DEG, 0, &lag);
    printf("tremble: %.1f px without, %.1f px with\n", raw, calm);
    OK(calm < raw / 8, "the picture still trembles");
    calm = spread(.35, 1.5 * DEG, 60 * DEG, &lag);
    printf("in a turn of 60 deg/s: %.1f px, %.1f deg behind\n", calm, lag / DEG);
    OK(lag <= LIMIT + 1e-6 && calm < raw / 2, "a turn is not followed well");
    spread(.35, 25 * DEG, 200 * DEG, &lag);                          /* wild: no corner may leave the lens (checked inside) */

    /* lying down: on the side the picture is level like in any other position, and neither passing the vertical
       nor turning upside down makes it flip. shown: how far the picture turns from one frame to the next,
       beyond what the head did */
    for (int kind = 0; kind < 3; ++kind) {
        Steady z = steady_new(flat, .35, 1);
        Rot shown = {{{0}}}, was = shown;
        double worst = 0, end = 0;
        for (int i = 0; i < 1200; ++i) {
            const double k = i / 1200., w = .6 * DEG * sin(i * .2);
            Rot h = kind == 0 ? rot_angles(w, w, 90 * DEG * fmin(1, 3 * k)) : kind == 1 ? rot_angles(w, w, 200 * DEG * k) : rot_angles(0, (30 + 110 * k) * DEG + w, 0);
            quat_of(h, q);
            Rot now = rot_mul(h, steady_view(&z, q, 1 + (uint64_t)i * 16666667ull));
            if (i > 5) worst = fmax(worst, turned(shown, now) - turned(was, h));
            shown = now; was = h;
        }
        angles_of(shown, &y, &p, &end);
        OK(worst < 3 * DEG, "lying down %d: the picture jumps by %.1f deg", kind, worst / DEG);
        if (!kind) OK(fabs(end) < 1 * DEG, "on the side the horizon leans by %.1f deg", end / DEG);
    }

    /* picked up, put down, tracking lost and found: the pose jumps anywhere, even to nonsense. The view has to
       be back on the head within a second, and working it out must not take longer than usual. It once blew up
       here and spun for over a minute, with no picture for anybody */
    Steady j = steady_new(flat, .35, 1);
    for (int up = 0; up < 2; ++up) for (int far = 0; far < 2; ++far) {
        const double by = (far ? 40 : 5) * DEG;
        double y0, p0, y1, p1, r1;
        j = steady_new(flat, .35, 1);
        quat_of(rot_angles(0, 0, 0), q);
        for (int i = 0; i < 100; ++i) steady_view(&j, q, 1 + (uint64_t)i * 12500000ull);
        quat_of(rot_angles(up ? 0 : by, up ? by : 0, 0), q);
        angles_of(rot_mul(rot_quat(q), j.aim), &y0, &p0, &r1);
        angles_of(rot_mul(rot_quat(q), steady_view(&j, q, 1 + 100 * 12500000ull)), &y1, &p1, &r1);
        const double off = up ? fabs(p1 - p0) : fabs(wrap(y1 - y0));
        OK(far ? off < 1e-6 : off > 3 * DEG, "%s by %.0f deg: %.2f deg behind", up ? "up" : "left", by / DEG, off / DEG);
    }
    j = steady_new(flat, .35, 1);
    const clock_t began = clock();
    uint32_t seed = 1;
    for (int i = 0; i < 40000; ++i) {
        static double at[3];
        if (i % 97 == 0) for (int k = 0; k < 3; ++k) { seed = seed * 1664525u + 1013904223u; at[k] = ((seed >> 8) % 6283) / 1000. - M_PI; }
        quat_of(rot_angles(at[0] + .3 * sin(i * .05), at[1] / 2, at[2]), q);
        if (i % 1009 == 0) q[0] = q[1] = q[2] = q[3] = NAN;
        Rot w = steady_view(&j, q, 1 + (uint64_t)i * 12500000ull);
        if (i % 1009 == 0) continue;
        double sum = 0;
        for (int k = 0; k < 9; ++k) sum += w.m[k / 3][k % 3] * w.m[k / 3][k % 3];
        OK(fabs(sum - 3) < 1e-6, "not a rotation any more at %d", i);
        OK(fabs(j.yaw.vel) < 100 && fabs(j.pitch.vel) < 100 && fabs(j.roll.vel) < 100, "blown up at %d", i);
        if (failed > 20) break;
    }
    OK(clock() - began < 5 * CLOCKS_PER_SEC, "took %.1f s", (double)(clock() - began) / CLOCKS_PER_SEC);

    /* a tilted head, a level horizon; and none when that is off */
    Steady s = steady_new(flat, .35, 1);
    quat_of(rot_angles(0, 0, 15 * DEG), q);
    Rot v = {{{0}}};
    for (int i = 0; i < 500; ++i) v = steady_view(&s, q, 1 + i * 11000000ull);
    angles_of(rot_mul(rot_quat(q), v), &y, &p, &r);
    OK(fabs(r) < .01, "horizon tilted by %.2f deg", r / DEG);
    s = steady_new(flat, 0, 0);
    v = steady_view(&s, q, 1);
    angles_of(rot_mul(rot_quat(q), v), &y, &p, &r);
    OK(fabs(r - 15 * DEG) < 1e-6, "switched off, and still changes the picture");

    /* the pose file: between samples, a little ahead, and a source that stopped */
    for (int i = 0; i < 1500; ++i) {
        quat_of(rot_angles(i * .001, 0, 0), q);
        PoseSample *w = &F.ring[i % POSE_N];
        w->t_ns = 1000000000ull + (uint64_t)i * 2000000ull;
        for (int k = 0; k < 4; ++k) w->q[k] = (float)q[k];
        F.count = (uint64_t)i + 1;
    }
    PoseMap m = {.f = &F};
    uint64_t newest = 1000000000ull + 1499 * 2000000ull;
    double at[] = {1400.5, 1499, 1504}, want[] = {1.4005, 1.499, 1.504};
    for (int i = 0; i < 3; ++i) {
        OK(pose_at(&m, 1000000000ull + (uint64_t)(at[i] * 2e6), q), "no pose at sample %.1f", at[i]);
        angles_of(rot_quat(q), &y, &p, &r);
        OK(fabs(y - want[i]) < 2e-4, "yaw %.5f at sample %.1f, wanted %.5f", y, at[i], want[i]);
    }
    OK(!pose_at(&m, newest + 100000000ull, q), "a source that stopped 100 ms ago is still believed");
    puts(failed ? "FAILED" : "all good");
    return failed ? 1 : 0;
}
