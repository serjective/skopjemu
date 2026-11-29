#ifndef SKOPJEMU_DISPLAY_PROFILE_H
#define SKOPJEMU_DISPLAY_PROFILE_H
#include <stdint.h>
// Samples measure host API intervals, not frame latency or CPU/GPU usage.
// Retrieval may run deferred CA work.
typedef struct sk_display_poll_sample {
    uint64_t sequence; // zero means no profiled poll since enabling
    uint64_t started_ns;
    uint64_t total_ns;
    uint64_t layout_ns;
    uint64_t retrieve_ns;
    uint64_t send_ns;
    uint64_t update_ns;
    uint64_t cleanup_ns;
    uint64_t events;
    uint64_t layer_updates;
    uint64_t tile_updates;
} sk_display_poll_sample;
// Phase times exclude small bookkeeping gaps, so their sum is <= total_ns.
// Disabling preserves the last record; enabling clears it along with counters.
void sk_display_get_last_poll(void *context, sk_display_poll_sample *sample);
// Experimental full-surface transport counters. Zero for the production tile
// presenter. Counters are lifetime totals (unaffected by profile reset), including
// warmup; enabled/pending/live_bytes describe current state. No GPU timing.
typedef struct sk_display_buffer_statistics {
    uint64_t enabled;
    // Current state, not a counter: staging pixels still await a safe surface.
    // Zero only proves host submission, never physical display completion.
    uint64_t pending;
    uint64_t submissions;
    uint64_t busy;
    uint64_t failures;
    uint64_t allocations;
    uint64_t reuses;
    uint64_t upload_bytes; // actual active bytes repaired in surfaces, excluding row padding
    uint64_t live_bytes;
} sk_display_buffer_statistics;
void sk_display_get_buffer_statistics(void *context, sk_display_buffer_statistics *statistics);
#endif
