#ifndef SKOPJEMU_DISPLAY_H
#define SKOPJEMU_DISPLAY_H
#include <stdint.h>
#include "display_profile.h"
#include "window_controls.h"

void *sk_display_controls(void *context);
// Main-thread-only AppKit boundary. No VM/session/device/guest RAM state here.
// Defensive CPU-image bound, matching display.maximum_dimension in Yugolang.
// A tightly packed BGRA8 image at this square extent occupies at most 36 MiB.
enum { SK_DISPLAY_MAXIMUM_DIMENSION = 3072 };
enum {
    SK_DISPLAY_SCALING_NONE = 0, // pinned content: one guest pixel per backing pixel
    SK_DISPLAY_SCALING_FIT = 1, // explicit opt-in: resize and aspect-fit with nearest sampling
    SK_DISPLAY_SCALING_SHARP = 2, // aspect-fit with sharp bilinear filtering
    SK_DISPLAY_SCALING_INTEGER = 3 // whole backing-pixel multiples, minimum 1x
};
void *sk_display_open(int32_t scaling);
void sk_display_close(void *context);
// Process-wide Dock and Command-Tab icon, shared with the Virtualization.framework
// window. Executables are unbundled (no Info.plist CFBundleIconFile), so AppKit
// otherwise shows the generic executable icon. image holds an encoded image file
// such as PNG; it is copied before returning, so it need not outlive the call.
// Returns 1 when installed. Returns 0 off the main thread, for an empty range or
// for bytes no NSImage representation can decode; the previous icon then remains.
int32_t sk_application_set_icon(const uint8_t *image, int32_t count);
// Copies tightly packed top-left BGRA8 synchronously. NULL clears to black.
int32_t sk_display_present(void *context, const uint8_t *pixels, int32_t width, int32_t height);
// Start a replacement CPU surface; fill its tiles before polling/drawing.
int32_t sk_display_begin(void *context, int32_t width, int32_t height, int32_t tile_edge);
int32_t sk_display_tile(void *context, int32_t index, const uint8_t *pixels, int32_t width, int32_t height);
// Straight-alpha BGRA cursor; NULL hides it. Position is signed guest pixels
// after hotspot adjustment, independent of host scale and surface uploads.
int32_t sk_display_cursor(void *context, const uint8_t *pixels, int32_t width, int32_t height);
void sk_display_move_cursor(void *context, int64_t x, int64_t y);
// Dispatch at most 64 queued events with no intentional wait: 0 continues,
// 1 requests close. This bounds event count, not elapsed time: AppKit may commit
// Core Animation transactions or enter a native tracking loop while polling.
int32_t sk_display_poll(void *context);
// Snapshot, not a queue or a consumed event. Sequence changes on each callback;
// has_tick distinguishes initial/reset waiting from a valid sequence of zero.
// wait_ms is a bounded relative hint, not a timestamp in the guest clock domain.
enum {
    SK_DISPLAY_TIMING_TIMER = 0, // API unavailable or visible callback source stalled
    SK_DISPLAY_TIMING_REFRESH = 1,
    SK_DISPLAY_TIMING_SUSPENDED = 2 // hidden, minimized, occluded or off-screen
};
typedef struct sk_display_timing {
    uint32_t mode;
    int32_t has_tick;
    uint64_t sequence;
    int32_t wait_ms;
} sk_display_timing;
void sk_display_get_timing(void *context, sk_display_timing *timing);
// Opt-in main-thread measurements. Times are elapsed nanoseconds, not GPU time
// or physical display latency. Enabling starts a fresh interval; disabling
// preserves the last counters. Image time includes copying native-owned bytes.
// Legacy draw counters describe the former NSView raster pass and are now zero.
// Layer counters below describe CPU-side scene updates, never compositor/GPU time.
typedef struct sk_display_statistics {
    uint64_t image_ns;
    uint64_t draw_ns;
    uint64_t images;
    uint64_t draws;
    uint64_t tile_draws;
    uint64_t cursor_draws;
    // Poll includes pending layer layout, event retrieval/dispatch, updateWindows
    // and pool cleanup. dispatch_ns measures only the retrieval/dispatch interval.
    // Retrieval may run AppKit work too; these are boundaries, not CPU categories.
    uint64_t poll_ns;
    uint64_t dispatch_ns;
    uint64_t update_ns;
    uint64_t polls;
    uint64_t events;
    uint64_t max_poll_ns;
    // Main-thread layer-tree updates, not compositor draws or physical frames.
    // The historical draw fields above remain zero for the hosted-layer path.
    uint64_t layer_ns;
    uint64_t layer_updates;
    uint64_t tile_updates;
    uint64_t cursor_updates;
} sk_display_statistics;
void sk_display_profile(void *context, int32_t enabled);
void sk_display_get_statistics(void *context, sk_display_statistics *statistics);
// Legacy fit mode only (not sharp/integer): latest settled content size in logical points, independent of
// backing scale. Pinned mode never requests guest modes from host geometry.
// Returns 1 once for each coalesced native resize.
int32_t sk_display_next_size(void *context, int32_t *width, int32_t *height);
// Owned native input records; code is a macOS physical keycode or button number.
// Absolute coordinates are normalized to the image (excluding letterboxing);
// host capture accumulates motion into the same axes without changing the ABI.
// Relative coordinates are signed motion counts, independent of image fitting.
enum {
    SK_DISPLAY_INPUT_KEY = 1,
    SK_DISPLAY_INPUT_BUTTON = 2,
    SK_DISPLAY_INPUT_ABSOLUTE = 3,
    SK_DISPLAY_INPUT_SCROLL = 4,
    SK_DISPLAY_INPUT_RELEASE = 5,
    SK_DISPLAY_INPUT_RELATIVE = 6, // signed motion counts, positive right/down
    SK_DISPLAY_INPUT_CAPACITY = 256, // bounded main-thread input mailbox
    SK_DISPLAY_COORDINATE_MAX = 32767
};
typedef struct sk_display_event {
    uint32_t kind;
    int32_t code;
    int32_t value;
    int32_t x;
    int32_t y;
} sk_display_event;
int32_t sk_display_next_input(void *context, sk_display_event *event);
// Generation or eligibility changes revoke capture and discard queued input.
// relative is a fixed guest-device capability, enabled is session eligibility.
void sk_display_input_state(void *context, int32_t relative, int32_t enabled, uint64_t generation);
void sk_display_discard_input(void *context);
enum { SK_DISPLAY_CLIPBOARD_COPY = 1, SK_DISPLAY_CLIPBOARD_PASTE = 2 };
// Explicit menu actions only. A session generation change drops queued actions.
void sk_display_clipboard_state(void *context, int32_t copy, int32_t paste, uint64_t generation);
int32_t sk_display_clipboard_action(void *context);
// NULL selects the general pasteboard; a named board supports isolated SDK tests.
// All functions are main-thread only. Reads never truncate, writes compare the
// revision captured by Copy so a delayed guest reply cannot replace newer text.
int64_t sk_clipboard_revision(const char *name);
int32_t sk_clipboard_read(const char *name, uint8_t *bytes, int32_t capacity);
int32_t sk_clipboard_write(const char *name, const uint8_t *bytes, int32_t count, int64_t revision);
#endif
