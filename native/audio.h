#pragma once
#include <stdint.h>

// Narrow Audio Queue ABI. One Yugo audio thread owns all calls. Callbacks only
// return preallocated buffer slots; no guest/device state or PCM policy lives here.
typedef struct sk_audio_observation {
    uint64_t submitted_frames;
    uint64_t played_frames;
    int32_t discontinuity;
} sk_audio_observation;
// Creation only allocates the owner context. A failed open still belongs to the
// caller, which must retry close if synchronous SDK disposal fails.
void *sk_audio_create(void);
int32_t sk_audio_open(void *context);
int32_t sk_audio_close(void *context);
// 1 submitted, 0 all slots still owned by Audio Queue, -1 host failure.
int32_t sk_audio_enqueue(void *context, const uint8_t *bytes, int32_t count);
int32_t sk_audio_start(void *context);
int32_t sk_audio_pause(void *context);
int32_t sk_audio_clear(void *context);
// 0 observation, 1 hardware timeline not ready yet, -1 host failure.
int32_t sk_audio_observe(void *context, sk_audio_observation *observation);
int32_t sk_audio_route_current(void *context);
