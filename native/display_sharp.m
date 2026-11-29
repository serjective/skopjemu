#import "display_sharp.h"
#include "display.h"
#include <stdatomic.h>
#include <simd/simd.h>

// Sharp bilinear contracts interpolation to a one-output-pixel transition
// around each source-pixel boundary. At integral enlargement, output centers
// land entirely on source colors. At reduction, it becomes ordinary bilinear.
// Full-surface texture coordinates allow filtering across dirty-tile edges.
static NSString *const sharpSource = @
"#include <metal_stdlib>\n"
"using namespace metal;\n"
"struct Parameters { float2 outputSize; float2 sourceSize; float2 cursorOrigin; float2 cursorSize; };\n"
"vertex float4 screen_vertex(uint index [[vertex_id]]) {\n"
"    const float2 positions[3] = { float2(-1,-1), float2(3,-1), float2(-1,3) };\n"
"    return float4(positions[index], 0, 1);\n"
"}\n"
"float2 sharp_position(float2 position, float2 scale) {\n"
"    float2 center = floor(position - 0.5) + 0.5;\n"
"    float2 fraction = position - center;\n"
"    return center + clamp((fraction - 0.5) * max(scale, 1.0) + 0.5, 0.0, 1.0);\n"
"}\n"
"float4 cursor_pixel(texture2d<float> image, int2 pixel, float2 size) {\n"
"    if (any(pixel < 0) || any(pixel >= int2(size))) return float4(0);\n"
"    float4 color = image.read(uint2(pixel));\n"
"    return float4(color.rgb * color.a, color.a);\n"
"}\n"
"fragment float4 sharp_fragment(float4 position [[position]],\n"
"    texture2d<float> source [[texture(0)]], texture2d<float> cursor [[texture(1)]],\n"
"    constant Parameters &p [[buffer(0)]]) {\n"
"    float2 scale = p.outputSize / p.sourceSize;\n"
"    float2 guest = position.xy / scale;\n"
"    constexpr sampler linearSampler(coord::normalized, address::clamp_to_edge, filter::linear);\n"
"    float3 background = source.sample(linearSampler, sharp_position(guest, scale) / p.sourceSize).rgb;\n"
"    float2 cursorPosition = sharp_position(guest - p.cursorOrigin, scale) - 0.5;\n"
"    int2 pixel = int2(floor(cursorPosition));\n"
"    float2 weight = fract(cursorPosition);\n"
"    float4 top = mix(cursor_pixel(cursor, pixel, p.cursorSize),\n"
"                     cursor_pixel(cursor, pixel + int2(1,0), p.cursorSize), weight.x);\n"
"    float4 bottom = mix(cursor_pixel(cursor, pixel + int2(0,1), p.cursorSize),\n"
"                        cursor_pixel(cursor, pixel + int2(1,1), p.cursorSize), weight.x);\n"
"    float4 foreground = mix(top, bottom, weight.y);\n"
"    return float4(foreground.rgb + background * (1.0 - foreground.a), 1);\n"
"}\n";

// Matches the Metal constant buffer's four aligned float2 fields, in pixels.
typedef struct {
    vector_float2 outputSize;
    vector_float2 sourceSize;
    vector_float2 cursorOrigin;
    vector_float2 cursorSize;
} SharpParameters;

@implementation SKSharpRenderer {
    id<MTLRenderPipelineState> _pipeline;
    id<MTLTexture> _surface;
    id<MTLTexture> _cursorTexture;
    NSArray *_uploadedTiles;
    id _uploadedCursor;
    NSInteger _tileEdge;
}
- (instancetype)init {
    self = [super init];
    if (!self) return nil;
    _device = MTLCreateSystemDefaultDevice();
    _queue = [_device newCommandQueue];
    if (!_queue) return nil;
    NSError *error = nil;
    id<MTLLibrary> library = [_device newLibraryWithSource:sharpSource options:nil error:&error];
    if (!library) {
        NSLog(@"Could not compile sharp display filtering: %@", error);
        return nil;
    }
    MTLRenderPipelineDescriptor *descriptor = [MTLRenderPipelineDescriptor new];
    descriptor.vertexFunction = [library newFunctionWithName:@"screen_vertex"];
    descriptor.fragmentFunction = [library newFunctionWithName:@"sharp_fragment"];
    descriptor.colorAttachments[0].pixelFormat = MTLPixelFormatBGRA8Unorm;
    _pipeline = [_device newRenderPipelineStateWithDescriptor:descriptor error:&error];
    _cursorTexture = [self textureWidth:1 height:1]; // Bound even when the cursor is hidden.
    if (!_queue || !_pipeline || !_cursorTexture) {
        NSLog(@"Could not initialize sharp display filtering: %@", error);
        return nil;
    }
    return self;
}
- (id<MTLTexture>)textureWidth:(NSUInteger)width height:(NSUInteger)height {
    MTLTextureDescriptor *descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
        width:width height:height mipmapped:NO];
    descriptor.storageMode = MTLStorageModePrivate;
    descriptor.usage = MTLTextureUsageShaderRead;
    return [_device newTextureWithDescriptor:descriptor];
}
- (BOOL)uploadImage:(CGImageRef)image texture:(id<MTLTexture>)texture
                 x:(NSUInteger)x y:(NSUInteger)y blit:(id<MTLBlitCommandEncoder>)blit {
    // copiedImage's providers retain tightly packed native-owned BGRA bytes.
    // Blits, rather than replaceRegion, order writes after any preceding GPU
    // read of the private texture. Command buffers retain their staging buffers.
    CFDataRef data = CGDataProviderCopyData(CGImageGetDataProvider(image));
    if (!data) return NO;
    NSUInteger width = CGImageGetWidth(image), height = CGImageGetHeight(image);
    NSUInteger rowBytes = width * 4;
    id<MTLBuffer> buffer = [_device newBufferWithBytes:CFDataGetBytePtr(data)
        length:rowBytes * height options:MTLResourceStorageModeShared];
    CFRelease(data);
    if (!buffer) return NO;
    [blit copyFromBuffer:buffer sourceOffset:0 sourceBytesPerRow:rowBytes
        sourceBytesPerImage:rowBytes * height sourceSize:MTLSizeMake(width, height, 1)
        toTexture:texture destinationSlice:0 destinationLevel:0 destinationOrigin:MTLOriginMake(x, y, 0)];
    _uploadedBytes += rowBytes * height;
    return YES;
}
- (BOOL)encodeTiles:(NSArray *)tiles width:(NSInteger)width height:(NSInteger)height
          tileEdge:(NSInteger)edge cursor:(id)cursor x:(int64_t)x y:(int64_t)y
            target:(id<MTLTexture>)target command:(id<MTLCommandBuffer>)command {
    if (!_surface || _surface.width != (NSUInteger)width || _surface.height != (NSUInteger)height || _tileEdge != edge) {
        _surface = [self textureWidth:width height:height];
        _uploadedTiles = nil;
        _tileEdge = edge;
    }
    if (!_surface || !command || !target) return NO;
    id<MTLBlitCommandEncoder> blit = [command blitCommandEncoder];
    if (!blit) return NO;
    NSInteger columns = (width + edge - 1) / edge;
    BOOL valid = YES;
    for (NSUInteger index = 0; index < tiles.count; ++index) {
        id image = tiles[index];
        // A replacement surface must be completely filled before presentation.
        if (image == NSNull.null) { valid = NO; break; }
        if (index < _uploadedTiles.count && image == _uploadedTiles[index]) continue;
        if (![self uploadImage:(__bridge CGImageRef)image texture:_surface
            x:(index % columns) * edge y:(index / columns) * edge blit:blit]) { valid = NO; break; }
    }
    CGImageRef cursorImage = (__bridge CGImageRef)cursor;
    if (valid && cursor && cursor != _uploadedCursor) {
        _cursorTexture = [self textureWidth:CGImageGetWidth(cursorImage) height:CGImageGetHeight(cursorImage)];
        valid = _cursorTexture && [self uploadImage:cursorImage texture:_cursorTexture x:0 y:0 blit:blit];
    }
    [blit endEncoding];
    if (!valid) return NO;
    _uploadedTiles = tiles;
    _uploadedCursor = cursor;
    MTLRenderPassDescriptor *pass = [MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture = target;
    pass.colorAttachments[0].loadAction = MTLLoadActionDontCare; // Full-screen triangle covers every pixel.
    pass.colorAttachments[0].storeAction = MTLStoreActionStore;
    id<MTLRenderCommandEncoder> render = [command renderCommandEncoderWithDescriptor:pass];
    if (!render) return NO;
    SharpParameters parameters = {
        .outputSize = {(float)target.width, (float)target.height},
        .sourceSize = {(float)width, (float)height},
        // A cursor outside the bounded source cannot contribute, even if its
        // signed guest coordinates exceed float's exact integer range.
        .cursorOrigin = {(float)x, (float)y},
        .cursorSize = {cursor ? (float)CGImageGetWidth(cursorImage) : 0,
                       cursor ? (float)CGImageGetHeight(cursorImage) : 0}
    };
    if (x < -SK_DISPLAY_MAXIMUM_DIMENSION || y < -SK_DISPLAY_MAXIMUM_DIMENSION || x >= width || y >= height) {
        parameters.cursorSize = (vector_float2){0, 0};
        parameters.cursorOrigin = (vector_float2){0, 0};
    }
    [render setRenderPipelineState:_pipeline];
    [render setFragmentTexture:_surface atIndex:0];
    [render setFragmentTexture:_cursorTexture atIndex:1];
    [render setFragmentBytes:&parameters length:sizeof(parameters) atIndex:0];
    [render drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [render endEncoding];
    return YES;
}
@end

@implementation SKSharpPresenter {
    SKSharpRenderer *_renderer;
    dispatch_queue_t _work;
    atomic_bool _busy;
    atomic_bool _failed;
    atomic_bool _retry;
    atomic_uint_fast64_t _completedFrames;
}
- (instancetype)init {
    self = [super init];
    if (!self) return nil;
    _renderer = [SKSharpRenderer new];
    if (!_renderer) return nil;
    _work = dispatch_queue_create("org.skopjemu.display.sharp", DISPATCH_QUEUE_SERIAL);
    _layer = [CAMetalLayer layer];
    _layer.device = _renderer.device;
    _layer.pixelFormat = MTLPixelFormatBGRA8Unorm;
    _layer.opaque = YES;
    _layer.allowsNextDrawableTimeout = YES;
    CGColorSpaceRef colorSpace = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    _layer.colorspace = colorSpace;
    // CAMetalLayer retains its colorspace (CAMetalLayer.h); release our owner.
    CGColorSpaceRelease(colorSpace);
    atomic_init(&_busy, false);
    atomic_init(&_failed, false);
    atomic_init(&_retry, false);
    atomic_init(&_completedFrames, 0);
    return self;
}
- (BOOL)failed { return atomic_load(&_failed); }
- (BOOL)pending { return atomic_load(&_retry); }
- (uint64_t)completedFrames { return atomic_load(&_completedFrames); }
- (BOOL)submitTiles:(NSArray *)tiles width:(NSInteger)width height:(NSInteger)height
          tileEdge:(NSInteger)edge cursor:(id)cursor x:(int64_t)x y:(int64_t)y {
    if (atomic_exchange(&_busy, true)) return NO;
    atomic_store(&_retry, false);
    NSArray *snapshot = [tiles copy]; // Tile images are immutable; no frame flattening/copy here.
    dispatch_async(_work, ^{
        @autoreleasepool {
            // nextDrawable can wait for the compositor. Keep this and GPU waits
            // off the input/main thread, with only one outstanding submission.
            id<CAMetalDrawable> drawable = [self->_layer nextDrawable];
            if (!drawable) {
                atomic_store(&self->_retry, true);
                atomic_store(&self->_busy, false);
                return;
            }
            id<MTLCommandBuffer> command = [self->_renderer.queue commandBuffer];
            BOOL valid = [self->_renderer encodeTiles:snapshot width:width height:height tileEdge:edge
                cursor:cursor x:x y:y target:drawable.texture command:command];
            if (!valid) {
                atomic_store(&self->_failed, true);
                atomic_store(&self->_busy, false);
                return;
            }
            [command presentDrawable:drawable];
            [command addCompletedHandler:^(id<MTLCommandBuffer> completed) {
                if (completed.status == MTLCommandBufferStatusError) atomic_store(&self->_failed, true);
                else atomic_fetch_add(&self->_completedFrames, 1);
                atomic_store(&self->_busy, false);
            }];
            [command commit];
        }
    });
    return YES;
}
@end
