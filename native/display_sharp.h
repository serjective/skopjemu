#import <QuartzCore/QuartzCore.h>
#import <Metal/Metal.h>

// Host-owned BGRA images only. Neither object can access guest RAM or devices.
// The renderer is serially owned; the presenter schedules it off the UI thread.
@interface SKSharpRenderer : NSObject
@property(nonatomic, readonly) id<MTLDevice> device;
@property(nonatomic, readonly) id<MTLCommandQueue> queue;
@property(nonatomic, readonly) NSUInteger uploadedBytes;
- (BOOL)encodeTiles:(NSArray *)tiles width:(NSInteger)width height:(NSInteger)height
          tileEdge:(NSInteger)edge cursor:(id)cursor x:(int64_t)x y:(int64_t)y
            target:(id<MTLTexture>)target command:(id<MTLCommandBuffer>)command;
@end

@interface SKSharpPresenter : NSObject
@property(nonatomic, readonly) CAMetalLayer *layer;
@property(nonatomic, readonly) BOOL failed;
@property(nonatomic, readonly) BOOL pending;
// Completed GPU commands, not physical scanouts. Used by native acceptance.
@property(nonatomic, readonly) uint64_t completedFrames;
// NO means busy: retain the latest UI state and retry at the next event poll.
// There is at most one submitted frame, including drawable/GPU waits.
- (BOOL)submitTiles:(NSArray *)tiles width:(NSInteger)width height:(NSInteger)height
          tileEdge:(NSInteger)edge cursor:(id)cursor x:(int64_t)x y:(int64_t)y;
@end
