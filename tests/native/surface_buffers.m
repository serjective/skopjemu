#import <AppKit/AppKit.h>
#import <IOSurface/IOSurface.h>
#import "surface_buffers.h"
#include "display.h"
#include <assert.h>
#include <stdio.h>
#include <mach/mach.h>

static void surfacePixel(IOSurfaceRef surface, size_t x, size_t y, uint8_t blue, uint8_t green, uint8_t red) {
    assert(IOSurfaceLock(surface, kIOSurfaceLockReadOnly, NULL) == KERN_SUCCESS);
    const uint8_t *bytes = IOSurfaceGetBaseAddress(surface);
    size_t offset = y * IOSurfaceGetBytesPerRow(surface) + x * 4; // BGRA8
    assert(bytes[offset] == blue && bytes[offset + 1] == green && bytes[offset + 2] == red);
    assert(bytes[offset + 3] == UINT8_MAX); // scanout X must not leak into alpha
    assert(IOSurfaceUnlock(surface, kIOSurfaceLockReadOnly, NULL) == KERN_SUCCESS);
}
static void pressure(void) {
    SKSurfaceBuffers *buffers = [SKSurfaceBuffers new];
    CALayer *layer = [CALayer layer];
    IOSurfaceRef held[3] = {NULL}; // independent expected bound, not imported from implementation
    uint8_t pixels[] = {7, 11, 19, 0}; // arbitrary BGRA sample; X intentionally transparent
    assert(![buffers beginWidth:0 height:1]);
    assert(![buffers beginWidth:3073 height:1]); // one past the CPU-surface dimension bound
    assert([buffers beginWidth:1 height:1]);
    assert(buffers.statistics.pending == 1);
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    for (NSUInteger i = 0; i < 3; ++i) {
        pixels[0] = (uint8_t)i;
        assert([buffers copyPixels:pixels x:0 y:0 width:1 height:1]);
        assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
        assert(buffers.statistics.pending == 0);
        held[i] = (IOSurfaceRef)CFRetain((__bridge CFTypeRef)layer.contents);
        // Model an outstanding consumer independently of object retention. This
        // is the public IOSurface lifetime mechanism, not an internal test flag.
        IOSurfaceIncrementUseCount(held[i]);
        surfacePixel(held[i], 0, 0, (uint8_t)i, 11, 19);
    }
    assert(buffers.statistics.allocations == 3);
    for (NSUInteger i = 0; i < 10; ++i) {
        pixels[0] = (uint8_t)(100 + i); // distinct unpublished revisions
        assert([buffers copyPixels:pixels x:0 y:0 width:1 height:1]);
        assert([buffers submitToLayer:layer] == SKSurfaceBusy);
        assert(buffers.statistics.pending == 1); // ingestion alone is not submission
        assert(buffers.statistics.allocations == 3 && buffers.statistics.submissions == 3);
    }
    for (NSUInteger i = 0; i < 3; ++i) surfacePixel(held[i], 0, 0, (uint8_t)i, 11, 19);
    IOSurfaceDecrementUseCount(held[0]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert(buffers.statistics.pending == 0);
    assert((__bridge IOSurfaceRef)layer.contents == held[0]);
    surfacePixel(held[0], 0, 0, 109, 11, 19); // only the latest staged revision survives
    assert(buffers.statistics.allocations == 3 && buffers.statistics.reuses == 1);
    assert([buffers submitToLayer:layer] == SKSurfaceUnchanged);

    // The current layer lease protects slot 0 even though its system-wide usage
    // count is zero. The other two slots remain held, so another update is busy.
    pixels[0] = 200;
    assert([buffers copyPixels:pixels x:0 y:0 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceBusy);
    surfacePixel(held[0], 0, 0, 109, 11, 19);
    IOSurfaceIncrementUseCount(held[0]);
    assert([buffers beginWidth:2 height:2]);
    assert(![buffers copyPixels:pixels x:2 y:0 width:1 height:1]);
    assert(![buffers copyPixels:pixels x:-1 y:0 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceBusy);
    assert(!layer.contents); // a busy modeset must not expose old-mode pixels
    IOSurfaceDecrementUseCount(held[1]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    IOSurfaceRef resized = (__bridge IOSurfaceRef)layer.contents;
    assert(IOSurfaceGetWidth(resized) == 2 && IOSurfaceGetHeight(resized) == 2);
    surfacePixel(resized, 1, 1, 0, 0, 0); // empty new mode is opaque black
    [buffers clearLayer:layer];
    assert(!layer.contents && !buffers.pending && buffers.statistics.live_bytes == 0);
    assert(buffers.statistics.pending == 0);
    surfacePixel(held[0], 0, 0, 109, 11, 19); // clear releases, never overwrites consumers
    IOSurfaceDecrementUseCount(held[0]);
    IOSurfaceDecrementUseCount(held[2]);
    for (NSUInteger i = 0; i < 3; ++i) CFRelease(held[i]);
    [CATransaction commit];
}
static void copiedPixels(void) {
    SKSurfaceBuffers *buffers = [SKSurfaceBuffers new];
    CALayer *layer = [CALayer layer];
    // Three pixels per row deliberately differ from the native surface's aligned
    // row stride. Distinct corners and X values catch row/channel/alpha mistakes.
    uint8_t pixels[] = {1,2,3,0, 4,5,6,17, 7,8,9,255,
                       11,12,13,0, 14,15,16,17, 17,18,19,255};
    assert([buffers beginWidth:3 height:2]);
    assert([buffers copyPixels:pixels x:0 y:0 width:3 height:2]);
    memset(pixels, 0, sizeof(pixels));
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    IOSurfaceRef surface = (__bridge IOSurfaceRef)layer.contents;
    surfacePixel(surface, 0, 0, 1, 2, 3);
    surfacePixel(surface, 2, 0, 7, 8, 9);
    surfacePixel(surface, 0, 1, 11, 12, 13);
    surfacePixel(surface, 2, 1, 17, 18, 19);
    uint8_t update[] = {41,42,43,0};
    assert([buffers copyPixels:update x:2 y:1 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    surface = (__bridge IOSurfaceRef)layer.contents;
    surfacePixel(surface, 2, 1, 41, 42, 43);
    surfacePixel(surface, 2, 0, 7, 8, 9); // unchanged neighbor survives a partial update
    assert(buffers.statistics.upload_bytes == 2 * 3 * 2 * 4); // two complete BGRA8 submissions
    [buffers clearLayer:layer];
    [CATransaction commit];
}
static void surfaceImage(IOSurfaceRef surface, const uint8_t *expected, size_t width, size_t height) {
    assert(IOSurfaceGetWidth(surface) == width && IOSurfaceGetHeight(surface) == height);
    assert(IOSurfaceLock(surface, kIOSurfaceLockReadOnly, NULL) == KERN_SUCCESS);
    const uint8_t *bytes = IOSurfaceGetBaseAddress(surface);
    for (size_t y = 0; y < height; ++y) {
        for (size_t x = 0; x < width; ++x) {
            const uint8_t *actual = bytes + y * IOSurfaceGetBytesPerRow(surface) + x * 4;
            const uint8_t *wanted = expected + (y * width + x) * 4;
            assert(memcmp(actual, wanted, 3) == 0); // BGR unchanged; X is never alpha
            assert(actual[3] == UINT8_MAX);
        }
    }
    assert(IOSurfaceUnlock(surface, kIOSurfaceLockReadOnly, NULL) == KERN_SUCCESS);
}
static void accumulatedDamage(void) {
    // Three columns/two rows of 128-pixel copy cells, with a one-pixel right
    // edge and a three-pixel bottom edge. Expectations are independent literals
    // so changing production granularity requires reviewing the copy contract.
    const size_t width = 257, height = 131, imageBytes = width * height * 4;
    uint8_t *sourceStorage = malloc(imageBytes + 1);
    uint8_t *expected = malloc(imageBytes);
    assert(sourceStorage && expected);
    uint8_t *source = sourceStorage + 1; // deliberately unaligned 32-bit input
    for (size_t i = 0; i < imageBytes; ++i) source[i] = (uint8_t)(i * 17 + i / 19);
    memcpy(expected, source, imageBytes); // nonuniform channels/X expose conversion mistakes
    SKSurfaceBuffers *buffers = [SKSurfaceBuffers new];
    CALayer *layer = [CALayer layer];
    IOSurfaceRef held[3] = {NULL};
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    assert([buffers beginWidth:width height:height]);
    for (NSUInteger i = 0; i < 3; ++i) {
        // Only the first upload damages the whole staging image. Later slots
        // are new and must initialize fully even for a one-pixel upload. Keep
        // that warmup damage inside the first cell edited below, so subsequent
        // byte-count checks measure the intended sparse union.
        size_t uploadWidth = i == 0 ? width : 1;
        size_t uploadHeight = i == 0 ? height : 1;
        assert([buffers copyPixels:source x:0 y:0 width:uploadWidth height:uploadHeight]);
        assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
        held[i] = (IOSurfaceRef)CFRetain((__bridge CFTypeRef)layer.contents);
        IOSurfaceIncrementUseCount(held[i]); // force a different slot next time
        surfaceImage(held[i], source, width, height);
    }
    assert(buffers.statistics.allocations == 3);
    assert(buffers.statistics.upload_bytes == 3 * imageBytes);

    // Several changes while ALL slots are held must accumulate for every slot,
    // even though only the latest pixel value needs to survive in staging.
    const uint8_t first[] = {71, 81, 91, 0};
    const uint8_t latest[] = {101, 111, 121, 0};
    const uint8_t bottom[] = {131, 141, 151, 0};
    assert([buffers copyPixels:first x:0 y:0 width:1 height:1]);
    assert([buffers copyPixels:bottom x:128 y:128 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceBusy);
    assert([buffers copyPixels:latest x:0 y:0 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceBusy);
    memcpy(expected, latest, sizeof(latest));
    memcpy(expected + (128 * width + 128) * 4, bottom, sizeof(bottom));
    for (NSUInteger i = 0; i < 3; ++i) surfaceImage(held[i], source, width, height);
    uint64_t beforeBytes = buffers.statistics.upload_bytes;
    IOSurfaceDecrementUseCount(held[0]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents == held[0]);
    surfaceImage(held[0], expected, width, height);
    // Two separate dirty cells; bottom row clipped to the image's three rows.
    assert(buffers.statistics.upload_bytes - beforeBytes == (128 * 128 + 128 * 3) * 4);
    IOSurfaceIncrementUseCount(held[0]);

    // Slot 1 missed both earlier edits. Repair those AND the new right-edge
    // cell rather than copying only the most recent update into its stale image.
    const uint8_t corner[] = {161, 171, 181, 0};
    assert([buffers copyPixels:corner x:256 y:130 width:1 height:1]);
    memcpy(expected + (130 * width + 256) * 4, corner, sizeof(corner));
    beforeBytes = buffers.statistics.upload_bytes;
    IOSurfaceDecrementUseCount(held[1]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents == held[1]);
    surfaceImage(held[1], expected, width, height);
    assert(buffers.statistics.upload_bytes - beforeBytes == (128 * 128 + 128 * 3 + 1 * 3) * 4);
    const uint8_t *oldCorner = source + (130 * width + 256) * 4;
    surfacePixel(held[0], 256, 130, oldCorner[0], oldCorner[1], oldCorner[2]);
    IOSurfaceIncrementUseCount(held[1]);

    // One patch crosses both cell boundaries. Slot 2 has missed all revisions;
    // neighboring cells merge into spans without overwriting its consumer peers.
    uint8_t patch[3 * 3 * 4];
    memset(patch, 213, sizeof(patch)); // arbitrary distinct channels; X still ignored
    assert([buffers copyPixels:patch x:127 y:127 width:3 height:3]);
    for (size_t y = 127; y < 130; ++y) {
        for (size_t x = 127; x < 130; ++x) memset(expected + (y * width + x) * 4, 213, 4);
    }
    beforeBytes = buffers.statistics.upload_bytes;
    IOSurfaceDecrementUseCount(held[2]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents == held[2]);
    surfaceImage(held[2], expected, width, height);
    assert(buffers.statistics.upload_bytes - beforeBytes == (256 * 128 + 257 * 3) * 4);
    assert(![buffers copyPixels:patch x:257 y:0 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceUnchanged); // rejection created no damage
    IOSurfaceIncrementUseCount(held[2]);

    // A same-size replacement reuses the allocation but must invalidate every
    // pixel, including cells that were clean before all slots became busy.
    assert([buffers beginWidth:width height:height]);
    assert([buffers submitToLayer:layer] == SKSurfaceBusy && !layer.contents);
    beforeBytes = buffers.statistics.upload_bytes;
    IOSurfaceDecrementUseCount(held[0]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents == held[0]);
    assert(buffers.statistics.upload_bytes - beforeBytes == imageBytes);
    surfaceImage(held[2], expected, width, height); // replacement leaves leased pixels intact
    memset(expected, 0, imageBytes);
    surfaceImage(held[0], expected, width, height);
    assert(buffers.statistics.allocations == 3);
    [buffers clearLayer:layer];
    assert(buffers.statistics.live_bytes == 0);
    IOSurfaceDecrementUseCount(held[1]);
    IOSurfaceDecrementUseCount(held[2]);
    for (NSUInteger i = 0; i < 3; ++i) CFRelease(held[i]);
    [CATransaction commit];
    free(expected);
    free(sourceStorage);
}
static void maximumDamageCell(void) {
    // Exercise the last row AND column of the fixed grid at the profile limit.
    // The one-pixel edits must repair just the final 128x128 cell on reuse.
    SKSurfaceBuffers *buffers = [SKSurfaceBuffers new];
    CALayer *layer = [CALayer layer];
    const uint8_t first[] = {3, 5, 7, 0};
    const uint8_t latest[] = {11, 13, 17, 0};
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    assert([buffers beginWidth:3072 height:3072]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    IOSurfaceRef original = (IOSurfaceRef)CFRetain((__bridge CFTypeRef)layer.contents);
    assert([buffers copyPixels:first x:3071 y:3071 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted); // initializes a second slot
    assert([buffers copyPixels:latest x:3071 y:3071 width:1 height:1]);
    assert(![buffers copyPixels:first x:3072 y:3071 width:1 height:1]);
    assert(![buffers copyPixels:first x:3071 y:3072 width:1 height:1]);
    uint64_t beforeBytes = buffers.statistics.upload_bytes;
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents == original);
    assert(buffers.statistics.upload_bytes - beforeBytes == 128 * 128 * 4);
    surfacePixel(original, 3071, 3071, 11, 13, 17);
    surfacePixel(original, 3070, 3071, 0, 0, 0);
    surfacePixel(original, 0, 0, 0, 0, 0);
    [buffers clearLayer:layer];
    CFRelease(original);
    [CATransaction commit];
}
static void transportLease(void) {
    SKSurfaceBuffers *buffers = [SKSurfaceBuffers new];
    CALayer *layer = [CALayer layer];
    const uint8_t red[] = {0, 0, 255, 0};
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    assert([buffers beginWidth:1 height:1]);
    assert([buffers copyPixels:red x:0 y:0 width:1 height:1]);
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    IOSurfaceRef original = (__bridge IOSurfaceRef)layer.contents;
    // Live transport ports hold global usage while the local counter stays zero.
    mach_port_t port = IOSurfaceCreateMachPort(original);
    assert(port != MACH_PORT_NULL);
    assert(IOSurfaceGetUseCount(original) == 0 && IOSurfaceIsInUse(original));
    assert([buffers beginWidth:1 height:1]); // drops the local current-layer lease
    assert([buffers submitToLayer:layer] == SKSurfaceSubmitted);
    assert((__bridge IOSurfaceRef)layer.contents != original);
    assert(buffers.statistics.allocations == 2);
    [buffers clearLayer:layer];
    IOSurfaceRef received = IOSurfaceLookupFromMachPort(port);
    assert(received);
    surfacePixel(received, 0, 0, 0, 0, 255); // port-owned bytes survive local clear
    CFRelease(received);
    assert(mach_port_deallocate(mach_task_self(), port) == KERN_SUCCESS);
    [CATransaction commit];
}
static NSBitmapImageRep *capture(NSView *view) {
    [view layoutSubtreeIfNeeded];
    NSBitmapImageRep *bitmap = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
    bitmap = [bitmap bitmapImageRepByRetaggingWithColorSpace:NSColorSpace.sRGBColorSpace];
    [view cacheDisplayInRect:view.bounds toBitmapImageRep:bitmap];
    return bitmap;
}
static void color(NSBitmapImageRep *image, NSInteger x, NSInteger y, NSUInteger red, NSUInteger green, NSUInteger blue) {
    NSUInteger components[4] = {0};
    [image getPixel:components atX:x y:y];
    if (components[0] != red || components[1] != green || components[2] != blue) {
        fprintf(stderr, "pixel %ld,%ld = %lu,%lu,%lu expected %lu,%lu,%lu\n",
            (long)x, (long)y, components[0], components[1], components[2], red, green, blue);
    }
    assert(components[0] == red && components[1] == green && components[2] == blue);
}
static BOOL adapter(void) {
    void *context = sk_display_open(SK_DISPLAY_SCALING_FIT);
    assert(context);
    NSWindow *window = nil;
    for (NSWindow *candidate in NSApp.windows) {
        if ([candidate.title isEqualToString:@"Skopjemu — Guest display"]) window = candidate;
    }
    assert(window);
    // Let native activation/backing creation settle before capturing pixels.
    // A locked/occluded desktop is an unavailable test environment, not evidence
    // that IOSurface pixels rendered correctly or incorrectly.
    const CFTimeInterval readinessTimeoutSeconds = 2;
    CFTimeInterval deadline = CACurrentMediaTime() + readinessTimeoutSeconds;
    BOOL ready = NO;
    while (CACurrentMediaTime() < deadline) {
        assert(sk_display_poll(context) == 0);
        sk_display_timing timing = {0};
        sk_display_get_timing(context, &timing);
        if (timing.mode != SK_DISPLAY_TIMING_SUSPENDED &&
            (timing.mode != SK_DISPLAY_TIMING_REFRESH || timing.has_tick)) {
            ready = YES;
            break;
        }
        [NSThread sleepForTimeInterval:0.001]; // yield without blocking native callback delivery
    }
    if (!ready) {
        fprintf(stderr, "native window did not become visible and ready; window checks unavailable\n");
        sk_display_close(context);
        return NO;
    }
    [window setContentSize:NSMakeSize(400, 400)];
    // Independent corners catch channel swaps, orientation and transparent X.
    uint8_t pixels[] = {0,0,255,0, 0,255,0,0, 255,0,0,0, 255,255,255,0};
    assert(sk_display_present(context, pixels, 2, 2) == 0);
    memset(pixels, 0, sizeof(pixels)); // source lifetime ends synchronously
    assert(sk_display_poll(context) == 0);
    NSBitmapImageRep *image = capture(window.contentView);
    assert(image.pixelsWide > 0 && image.pixelsHigh > 0);
    color(image, image.pixelsWide / 4, image.pixelsHigh / 4, 255, 0, 0);
    color(image, 3 * image.pixelsWide / 4, image.pixelsHigh / 4, 0, 255, 0);
    color(image, image.pixelsWide / 4, 3 * image.pixelsHigh / 4, 0, 0, 255);
    color(image, 3 * image.pixelsWide / 4, 3 * image.pixelsHigh / 4, 255, 255, 255);
    sk_display_buffer_statistics before = {0};
    sk_display_get_buffer_statistics(context, &before);
    assert(before.enabled && before.submissions == 1);
    uint8_t cursor[] = {255,0,0,128}; // straight-alpha blue over the red corner
    assert(sk_display_cursor(context, cursor, 1, 1) == 0);
    sk_display_move_cursor(context, 0, 0);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 4, image.pixelsHigh / 4, 127, 0, 128);
    sk_display_buffer_statistics after = {0};
    sk_display_get_buffer_statistics(context, &after);
    assert(after.upload_bytes == before.upload_bytes && after.submissions == before.submissions);
    assert(sk_display_cursor(context, NULL, 0, 0) == 0);
    [window setContentSize:NSMakeSize(600, 300)];
    image = capture(window.contentView);
    color(image, 1, image.pixelsHigh / 2, 0, 0, 0); // letterbox after native resize
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 2, image.pixelsHigh / 2, 0, 0, 0);
    sk_display_get_buffer_statistics(context, &after);
    assert(after.live_bytes == 0);
    [window performClose:nil];
    assert(sk_display_poll(context) == 1);
    sk_display_close(context);
    return YES;
}
int main(int argc, const char **argv) {
    BOOL storageOnly = argc == 2 && strcmp(argv[1], "--storage-only") == 0;
    if (argc != 1 && !storageOnly) return 2;
    @autoreleasepool {
        pressure();
        copiedPixels();
        accumulatedDamage();
        maximumDamageCell();
        transportLease();
        if (!storageOnly && !adapter()) return 3;
    }
    if (storageOnly) puts("IOSurface storage: bounded pressure, latest image, leases, accumulated damage, mode/clear; window checks not run");
    else puts("IOSurface: bounded pressure, latest image, leases, accumulated damage, mode/clear, copied pixels, alpha, resize, close");
    return 0;
}
