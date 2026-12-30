// The file sfpose writes and sfenc reads. Plain memory, sequence by time stamp, no locks.
#ifndef SFPOSE_H
#define SFPOSE_H
#include <stddef.h>
#include <stdint.h>

#define POSE_MAGIC 0x32504653u        // "SFP2"
#define POSE_N 1024                   // two seconds at 500 Hz
#define LENS_N 129                    // grid over directions, in tangents from -LENS_SPAN to LENS_SPAN
#define LENS_SPAN 1.6

typedef struct { uint64_t t_ns; float q[4]; } PoseSample;             // w x y z, head to room; t_ns 0 = being written
typedef struct { float uv[LENS_N][LENS_N][2]; } PoseLens;            // direction -> place on the panel, 0..1 of one eye

typedef struct {
    uint32_t magic, size;
    float raw[2][4];                  // tangents of each eye's edges: left, right, top, bottom (y down)
    float turn[2][9];                 // each eye's axes in the head's, row by row: the two panels are mounted askew
    PoseLens lens[2];
    int32_t activity;                 // 0 idle, 1 in use, 2 just taken off, 3 standby
    uint32_t pad;
    uint64_t beat_ns, count;          // count: samples written so far, the newest is ring[(count - 1) % POSE_N]
    PoseSample ring[POSE_N];
} PoseFile;

// server/headpose.py reads these two at fixed places
_Static_assert(offsetof(PoseFile, activity) == 266368 && offsetof(PoseFile, beat_ns) == 266376, "change ACTIVITY_AT in server/headpose.py too");
#endif
