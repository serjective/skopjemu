#ifndef SKOPJEMU_SURFACE_BUFFERS_H
#define SKOPJEMU_SURFACE_BUFFERS_H
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#include "display_profile.h"

// Experimental host-only CPU-image transport. No guest resources, commands,
// addresses, fences or rendering policy cross this boundary. Main thread only.
typedef NS_ENUM(NSInteger, SKSurfaceSubmission) {
    SKSurfaceUnchanged,
    SKSurfaceSubmitted,
    SKSurfaceBusy, // retain only the latest staging image, retry on a later poll
    SKSurfaceFailed
};
@interface SKSurfaceBuffers : NSObject
@property(nonatomic, readonly) BOOL pending;
@property(nonatomic, readonly) sk_display_buffer_statistics statistics;
- (BOOL)beginWidth:(NSInteger)width height:(NSInteger)height;
- (BOOL)copyPixels:(const uint8_t *)pixels x:(NSInteger)x y:(NSInteger)y
            width:(NSInteger)width height:(NSInteger)height;
// Call within the caller's no-animation transaction. The layer is dedicated to
// this instance and must not be mutated elsewhere while a surface is attached.
- (SKSurfaceSubmission)submitToLayer:(CALayer *)layer;
- (void)clearLayer:(CALayer *)layer;
@end
#endif
