// Native boundary probe, not a guest/device implementation or a timing test.
// Keep records in bounded storage and print only after the window is closed.
#import <AppKit/AppKit.h>
#include "display.h"
#include "display_profile.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static const int tileEdge = 128; // match the current portable CPU-surface granularity
static const int bytesPerPixel = 4; // BGRA8, copied by the native boundary
static const double nanosecondsPerMillisecond = 1000000.0;
static const double nanosecondsPerSecond = 1000000000.0;
static const long maximumIterations = 10000; // bound trace memory and runtime
static const long maximumIntervalMs = 1000; // diagnostic pacing accepts up to one second
// Arbitrary distinct channel values; scanout's fourth (X) byte is ignored.
static const uint8_t darkPattern = 0x25;
static const uint8_t lightPattern = 0xa6;
typedef struct Record {
    uint64_t submit_ns;
    uint64_t resize_ns;
    int visible;
    sk_display_poll_sample poll;
    sk_display_buffer_statistics buffers;
} Record;

static uint64_t now(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }
static BOOL upload(void *context, int width, int height, const uint8_t *pixels, BOOL replace) {
    if (replace && sk_display_begin(context, width, height, tileEdge) != 0) return NO;
    int index = 0;
    for (int y = 0; y < height; y += tileEdge) {
        for (int x = 0; x < width; x += tileEdge) {
            // Solid-color tiles need no stride conversion for short edge tiles.
            if (sk_display_tile(context, index++, pixels, MIN(tileEdge, width - x),
                                MIN(tileEdge, height - y)) != 0) return NO;
        }
    }
    return YES;
}
static long number(const char *text, long minimum, long maximum) {
    char *end = NULL;
    long value = strtol(text, &end, 10);
    if (!text[0] || *end || value < minimum || value > maximum) return -1;
    return value;
}
int main(int argc, const char **argv) {
    if (argc != 4 && argc != 5) {
        fprintf(stderr, "usage: display_stalls mode|resize|full|pixel|cursor|idle iterations interval-ms [--require-visible]\n");
        return 2;
    }
    BOOL mode = strcmp(argv[1], "mode") == 0;
    BOOL resize = strcmp(argv[1], "resize") == 0;
    BOOL full = strcmp(argv[1], "full") == 0;
    BOOL idle = strcmp(argv[1], "idle") == 0;
    BOOL pixel = strcmp(argv[1], "pixel") == 0;
    BOOL cursor = strcmp(argv[1], "cursor") == 0;
    BOOL requireVisible = argc == 5 && strcmp(argv[4], "--require-visible") == 0;
    long iterations = number(argv[2], 1, maximumIterations);
    long intervalMs = number(argv[3], 0, maximumIntervalMs); // zero is deliberately unpaced
    if ((!mode && !resize && !full && !idle && !pixel && !cursor) ||
        iterations < 0 || intervalMs < 0 || (argc == 5 && !requireVisible)) return 2;
    Record *records = calloc((size_t)iterations, sizeof(Record));
    uint8_t *pixels = malloc((size_t)tileEdge * tileEdge * bytesPerPixel);
    if (!records || !pixels) {
        free(records);
        free(pixels);
        return 1;
    }
    int result = 0;
    @autoreleasepool {
        void *context = sk_display_open(SK_DISPLAY_SCALING_FIT);
        // Key-window activation is asynchronous and depends on desktop policy.
        NSWindow *window = nil;
        for (NSWindow *candidate in NSApp.windows) {
            if ([candidate.title isEqualToString:@"Skopjemu — Guest display"]) window = candidate;
        }
        if (!context || !window) {
            fprintf(stderr, "native display window could not be opened\n");
            if (context) sk_display_close(context);
            free(records);
            free(pixels);
            return 1;
        }
        // Two ordinary guest surface sizes; host window sizes below are logical
        // points and deliberately smaller than either full-screen surface.
        memset(pixels, darkPattern, (size_t)tileEdge * tileEdge * bytesPerPixel);
        if (!upload(context, 1920, 1080, pixels, YES)) result = 1;
        // Tiny opaque pointer; only position changes in the cursor workload.
        const uint8_t cursorPixels[] = {0, 0, 255, 255, 0, 255, 0, 255};
        if (cursor && sk_display_cursor(context, cursorPixels, 2, 1) != 0) result = 1;
        const uint64_t warmupNs = 250000000; // 250 ms for initial window/CA setup
        uint64_t warmupEnd = now() + warmupNs;
        while (!result && now() < warmupEnd) {
            if (sk_display_poll(context)) result = 1;
            [NSThread sleepForTimeInterval:0.001]; // yield between nonblocking polls
        }
        sk_display_profile(context, 1);
        for (long i = 0; !result && i < iterations; ++i) {
            @autoreleasepool {
                uint64_t started = now();
                if (resize) {
                    [window setContentSize:i % 2 ? NSMakeSize(800, 600) : NSMakeSize(960, 640)];
                    records[i].resize_ns = now() - started;
                }
                uint64_t submitting = now();
                if (mode || full) {
                    // Alternate colors so each upload contains changed pixels.
                    memset(pixels, i % 2 ? darkPattern : lightPattern,
                        (size_t)tileEdge * tileEdge * bytesPerPixel);
                    int width = mode && i % 2 ? 1024 : 1920;
                    int height = mode && i % 2 ? 768 : 1080;
                    if (!upload(context, width, height, pixels, mode)) result = 1;
                } else if (pixel) {
                    // One changed pixel still uploads its whole 128x128 tile,
                    // matching the portable presenter's damage granularity.
                    pixels[0] = i % 2 ? darkPattern : lightPattern;
                    if (sk_display_tile(context, 0, pixels, tileEdge, tileEdge) != 0) result = 1;
                } else if (cursor) {
                    sk_display_move_cursor(context, i % 1920, i % 1080);
                }
                records[i].submit_ns = now() - submitting;
                if (sk_display_poll(context)) result = 1;
                sk_display_get_last_poll(context, &records[i].poll);
                sk_display_get_buffer_statistics(context, &records[i].buffers);
                records[i].visible = (window.occlusionState & NSWindowOcclusionStateVisible) != 0;
                if (requireVisible && !records[i].visible) {
                    fprintf(stderr, "window occluded at iteration %ld; rejecting visible-window measurement\n", i);
                    result = 3;
                }
                // Fixed minimum start-to-start interval, not display-link pacing.
                // Never catch up with a burst after a slow call. Sleep is outside
                // all measured phases; deferred work can still reach the next poll.
                double remaining = intervalMs * nanosecondsPerMillisecond - (now() - started);
                if (remaining > 0) [NSThread sleepForTimeInterval:remaining / nanosecondsPerSecond];
            }
        }
        sk_display_close(context);
    }
    if (!result) {
        puts("iteration,submit_ns,resize_ns,visible,sequence,started_ns,total_ns,layout_ns,retrieve_ns,send_ns,update_ns,cleanup_ns,events,layer_updates,tile_updates,buffers_enabled,buffer_submissions,buffer_busy,buffer_failures,buffer_allocations,buffer_reuses,buffer_upload_bytes,buffer_live_bytes");
        for (long i = 0; i < iterations; ++i) {
            Record r = records[i];
            sk_display_poll_sample p = r.poll;
            printf("%ld,%llu,%llu,%d,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu",
                i, (unsigned long long)r.submit_ns, (unsigned long long)r.resize_ns, r.visible,
                (unsigned long long)p.sequence, (unsigned long long)p.started_ns,
                (unsigned long long)p.total_ns, (unsigned long long)p.layout_ns,
                (unsigned long long)p.retrieve_ns, (unsigned long long)p.send_ns,
                (unsigned long long)p.update_ns, (unsigned long long)p.cleanup_ns,
                (unsigned long long)p.events, (unsigned long long)p.layer_updates,
                (unsigned long long)p.tile_updates);
            sk_display_buffer_statistics b = r.buffers;
            printf(",%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu\n",
                (unsigned long long)b.enabled, (unsigned long long)b.submissions,
                (unsigned long long)b.busy, (unsigned long long)b.failures,
                (unsigned long long)b.allocations, (unsigned long long)b.reuses,
                (unsigned long long)b.upload_bytes, (unsigned long long)b.live_bytes);
        }
    }
    if (result == 1) fprintf(stderr, "native display closed or rejected an upload during measurement\n");
    free(records);
    free(pixels);
    return result;
}
