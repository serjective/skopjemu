#import "surface_buffers.h"
#include "display.h"
#import <IOSurface/IOSurface.h>
#import <CoreVideo/CVPixelBuffer.h>
#include <stdlib.h>
#include <string.h>

// Three is a host memory/pressure policy, not a guest queue depth. Never create
// an extra slot when all are in use. Each surface is bounded by the CPU ABI's
// 3072-pixel dimension limit, plus IOSurface's reported row/allocation alignment.
// Three image slots and staging total at most 144 MiB before native alignment.
enum { bufferCount = 3, maximumDimension = SK_DISPLAY_MAXIMUM_DIMENSION };
// Host copy granularity, independent of the caller's tile geometry. A bounded
// grid records damage accumulated since EACH buffer was last submitted. Cells
// may include unchanged pixels; adjacent dirty cells become one row-copy span.
enum {
    damageCellEdge = 128,
    damageGridEdge = (maximumDimension + damageCellEdge - 1) / damageCellEdge
};
static const size_t pixelBytes = 4; // staging BGRX8 -> opaque native BGRA8

static void copyOpaquePixels(uint8_t *restrict destination, const uint8_t *restrict source, size_t count) {
    // BGRX -> opaque BGRA in one pass, without alignment, typed-aliasing or host
    // endianness assumptions. Keep channel accesses explicit: the SDK's fortified
    // memcpy blocked vectorization of a memcpy/OR/memcpy word loop in Apple Clang.
    // Source is private staging; it cannot alias the destination IOSurface.
    for (size_t pixel = 0; pixel < count; ++pixel) {
        size_t offset = pixel * pixelBytes;
        destination[offset] = source[offset]; // blue
        destination[offset + 1] = source[offset + 1]; // green
        destination[offset + 2] = source[offset + 2]; // red
        destination[offset + 3] = UINT8_MAX; // ignore input X, force opaque alpha
    }
}

@implementation SKSurfaceBuffers {
    IOSurfaceRef _surfaces[bufferCount];
    BOOL _damage[bufferCount][damageGridEdge][damageGridEdge];
    IOSurfaceRef _current; // borrowed from _surfaces; local layer lease, not a sentinel index
    uint8_t *_staging;
    size_t _capacity;
    NSInteger _width;
    NSInteger _height;
    BOOL _pending;
    BOOL _replacement;
    sk_display_buffer_statistics _statistics;
}
- (BOOL)pending { return _pending; }
- (sk_display_buffer_statistics)statistics {
    sk_display_buffer_statistics result = _statistics;
    result.enabled = 1;
    result.pending = _pending;
    result.live_bytes = _capacity;
    for (NSUInteger i = 0; i < bufferCount; ++i) {
        if (_surfaces[i]) result.live_bytes += IOSurfaceGetAllocSize(_surfaces[i]);
    }
    return result;
}
- (void)dealloc {
    free(_staging);
    for (NSUInteger i = 0; i < bufferCount; ++i) {
        if (_surfaces[i]) CFRelease(_surfaces[i]);
    }
}
- (BOOL)beginWidth:(NSInteger)width height:(NSInteger)height {
    if (width <= 0 || height <= 0 || width > maximumDimension || height > maximumDimension) return NO;
    size_t bytes = (size_t)width * height * pixelBytes;
    if (bytes > _capacity) {
        void *storage = realloc(_staging, bytes);
        if (!storage) return NO; // leave the old complete staging image intact
        _staging = storage;
        _capacity = bytes;
    }
    _width = width;
    _height = height;
    // Staging keeps the caller's ignored X bytes. Opacity is established only
    // when copying to a native surface, avoiding a second pass over staging.
    memset(_staging, 0, bytes);
    // Even a same-size replacement invalidates ALL prior pixels. Old buffers
    // can retain their allocations, but none can reuse old image contents.
    memset(_damage, YES, sizeof(_damage));
    _pending = YES;
    _replacement = YES;
    return YES;
}
- (BOOL)copyPixels:(const uint8_t *)pixels x:(NSInteger)x y:(NSInteger)y
            width:(NSInteger)width height:(NSInteger)height {
    if (!pixels || x < 0 || y < 0 || width <= 0 || height <= 0 ||
        x > _width || y > _height || width > _width - x || height > _height - y) return NO;
    size_t sourceRowBytes = (size_t)width * pixelBytes;
    size_t stagingRowBytes = (size_t)_width * pixelBytes;
    uint8_t *firstRow = _staging + (size_t)y * stagingRowBytes + (size_t)x * pixelBytes;
    for (NSInteger row = 0; row < height; ++row) {
        memcpy(firstRow + row * stagingRowBytes, pixels + row * sourceRowBytes, sourceRowBytes);
    }
    NSInteger firstColumn = x / damageCellEdge;
    NSInteger lastColumn = (x + width - 1) / damageCellEdge;
    NSInteger firstCellRow = y / damageCellEdge;
    NSInteger lastCellRow = (y + height - 1) / damageCellEdge;
    for (NSUInteger slot = 0; slot < bufferCount; ++slot) {
        for (NSInteger cellRow = firstCellRow; cellRow <= lastCellRow; ++cellRow) {
            for (NSInteger column = firstColumn; column <= lastColumn; ++column) {
                _damage[slot][cellRow][column] = YES;
            }
        }
    }
    _pending = YES;
    return YES;
}
- (IOSurfaceRef)newSurface {
    size_t rowBytes = IOSurfaceAlignProperty(kIOSurfaceBytesPerRow, (size_t)_width * pixelBytes);
    size_t allocation = IOSurfaceAlignProperty(kIOSurfaceAllocSize, rowBytes * _height);
    if (rowBytes < (size_t)_width * pixelBytes || allocation < rowBytes * _height) return NULL;
    NSDictionary *properties = @{
        (id)kIOSurfaceWidth: @(_width), (id)kIOSurfaceHeight: @(_height),
        (id)kIOSurfaceBytesPerElement: @(pixelBytes),
        (id)kIOSurfaceBytesPerRow: @(rowBytes), (id)kIOSurfaceAllocSize: @(allocation),
        (id)kIOSurfacePixelFormat: @(kCVPixelFormatType_32BGRA)
    };
    IOSurfaceRef surface = IOSurfaceCreate((__bridge CFDictionaryRef)properties);
    if (!surface) return NULL;
    CGColorSpaceRef color = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CFPropertyListRef serialized = color ? CGColorSpaceCopyPropertyList(color) : NULL;
    if (color) CGColorSpaceRelease(color);
    if (!serialized) {
        CFRelease(surface);
        return NULL;
    }
    // IOSurfaceRef.h: kIOSurfaceColorSpace requires the serialized CGColorSpace,
    // not a name string or host monitor profile. Match the production sRGB path.
    IOSurfaceSetValue(surface, kIOSurfaceColorSpace, serialized);
    CFRelease(serialized);
    return surface;
}
- (uint64_t)copyDamageToSurface:(IOSurfaceRef)surface slot:(NSUInteger)slot {
    // The selected buffer is free, but can be many revisions behind staging.
    // Repair every cell dirtied since its last successful copy, including edits
    // accumulated while it was held by a consumer or while the pool was busy.
    uint8_t *destination = IOSurfaceGetBaseAddress(surface);
    size_t destinationRowBytes = IOSurfaceGetBytesPerRow(surface);
    size_t sourceRowBytes = (size_t)_width * pixelBytes;
    NSInteger columns = (_width + damageCellEdge - 1) / damageCellEdge;
    NSInteger rows = (_height + damageCellEdge - 1) / damageCellEdge;
    uint64_t copiedBytes = 0;
    for (NSInteger cellRow = 0; cellRow < rows; ++cellRow) {
        NSInteger firstY = cellRow * damageCellEdge;
        NSInteger endY = MIN(firstY + damageCellEdge, _height);
        NSInteger column = 0;
        while (column < columns) {
            if (!_damage[slot][cellRow][column]) {
                ++column;
                continue;
            }
            NSInteger firstX = column * damageCellEdge;
            do { ++column; } while (column < columns && _damage[slot][cellRow][column]);
            NSInteger endX = MIN(column * damageCellEdge, _width);
            size_t spanPixels = (size_t)(endX - firstX);
            size_t xBytes = (size_t)firstX * pixelBytes;
            for (NSInteger y = firstY; y < endY; ++y) {
                copyOpaquePixels(destination + y * destinationRowBytes + xBytes,
                    _staging + y * sourceRowBytes + xBytes, spanPixels);
            }
            copiedBytes += (uint64_t)(endY - firstY) * spanPixels * pixelBytes;
        }
    }
    return copiedBytes;
}
- (SKSurfaceSubmission)submitToLayer:(CALayer *)layer {
    if (!_pending) return SKSurfaceUnchanged;
    if (_replacement) {
        // A busy mode change shows black until its complete new image can be
        // submitted; it must never stretch old-mode pixels into the new geometry.
        layer.contents = nil;
        _current = NULL;
        _replacement = NO;
    }
    NSUInteger selected = bufferCount;
    // Prefer a free matching allocation before replacing a differently sized
    // free slot. A mode change cannot allocate an unbounded chain of old pools.
    for (NSUInteger pass = 0; pass < 2 && selected == bufferCount; ++pass) {
        for (NSUInteger i = 0; i < bufferCount; ++i) {
            IOSurfaceRef surface = _surfaces[i];
            // Live IOSurface transport ports hold global usage even when the local count
            // is zero. Recycle only when IsInUse is false; display callbacks cannot prove it.
            if (surface && (surface == _current || IOSurfaceIsInUse(surface))) continue;
            BOOL matches = surface && IOSurfaceGetWidth(surface) == (size_t)_width &&
                IOSurfaceGetHeight(surface) == (size_t)_height;
            if (pass == 0 && !matches) continue;
            selected = i;
            break;
        }
    }
    if (selected == bufferCount) {
        ++_statistics.busy;
        return SKSurfaceBusy;
    }
    IOSurfaceRef surface = _surfaces[selected];
    BOOL matches = surface && IOSurfaceGetWidth(surface) == (size_t)_width &&
        IOSurfaceGetHeight(surface) == (size_t)_height;
    if (!matches) {
        // Drop this unused allocation before allocating its replacement, keeping
        // the application-owned surface count at three even during mode churn.
        if (surface) CFRelease(surface);
        surface = [self newSurface];
        _surfaces[selected] = surface;
        if (!surface) {
            ++_statistics.failures;
            return SKSurfaceFailed;
        }
        ++_statistics.allocations;
        // A new allocation has no valid image, even when its dimensions match
        // a retired buffer. Initialize every active pixel before publishing it.
        memset(_damage[selected], YES, sizeof(_damage[selected]));
    }
    // AvoidSync rejects a required GPU readback rather than waiting for it.
    // A lock is a CPU cache-coherency operation, NOT the consumer lifetime fence;
    // local/current and global in-use checks above establish that lifetime.
    kern_return_t locked = IOSurfaceLock(surface, kIOSurfaceLockAvoidSync, NULL);
    if (locked == kIOReturnCannotLock) {
        ++_statistics.busy;
        return SKSurfaceBusy;
    }
    if (locked != KERN_SUCCESS) {
        ++_statistics.failures;
        return SKSurfaceFailed;
    }
    uint64_t copiedBytes = [self copyDamageToSurface:surface slot:selected];
    if (IOSurfaceUnlock(surface, kIOSurfaceLockAvoidSync, NULL) != KERN_SUCCESS) {
        ++_statistics.failures;
        return SKSurfaceFailed;
    }
    // Commit validity only after the copy/unlock succeeds. Other slots retain
    // their damage independently; clearing all slots here would revive stale
    // pixels as soon as a slower consumer releases an older surface.
    memset(_damage[selected], NO, sizeof(_damage[selected]));
    layer.contents = (__bridge id)surface; // CALayer.h supports IOSurfaceRef contents
    _current = surface;
    _pending = NO;
    ++_statistics.submissions;
    if (matches) ++_statistics.reuses;
    _statistics.upload_bytes += copiedBytes;
    return SKSurfaceSubmitted;
}
- (void)clearLayer:(CALayer *)layer {
    layer.contents = nil;
    _current = NULL;
    _pending = NO;
    _replacement = NO;
    _width = 0;
    _height = 0;
    free(_staging);
    _staging = NULL;
    _capacity = 0;
    memset(_damage, NO, sizeof(_damage));
    for (NSUInteger i = 0; i < bufferCount; ++i) {
        // Dropping our reference is safe even if the compositor still owns a
        // surface; unlike recycling, this does not mutate its storage.
        if (_surfaces[i]) CFRelease(_surfaces[i]);
        _surfaces[i] = NULL;
    }
}
@end
