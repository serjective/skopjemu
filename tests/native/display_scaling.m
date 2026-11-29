// Independent pixel expectations for the actual Metal shader, plus AppKit
// backing-pixel geometry. Blocking GPU readback belongs only to this test.
#import <AppKit/AppKit.h>
#import "display.h"
#import "display_sharp.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>

static id image(const uint8_t *bytes, size_t width, size_t height) {
    CFDataRef data = CFDataCreate(NULL, bytes, width * height * 4);
    CGDataProviderRef provider = CGDataProviderCreateWithCFData(data);
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGImageRef result = CGImageCreate(width, height, 8, 32, width * 4, space,
        kCGBitmapByteOrder32Little | kCGImageAlphaFirst, provider, NULL, false, kCGRenderingIntentDefault);
    CGColorSpaceRelease(space);
    CGDataProviderRelease(provider);
    CFRelease(data);
    return CFBridgingRelease(result);
}
static NSData *render(SKSharpRenderer *renderer, NSArray *tiles, NSInteger width, NSInteger height,
                      NSInteger outputWidth, NSInteger outputHeight, id cursor, int64_t x, int64_t y) {
    MTLTextureDescriptor *descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
        width:outputWidth height:outputHeight mipmapped:NO];
    descriptor.usage = MTLTextureUsageRenderTarget;
    descriptor.storageMode = MTLStorageModeShared;
    id<MTLTexture> target = [renderer.device newTextureWithDescriptor:descriptor];
    id<MTLCommandBuffer> command = [renderer.queue commandBuffer];
    assert([renderer encodeTiles:tiles width:width height:height tileEdge:1 cursor:cursor x:x y:y target:target command:command]);
    [command commit];
    [command waitUntilCompleted];
    assert(command.status == MTLCommandBufferStatusCompleted);
    NSMutableData *pixels = [NSMutableData dataWithLength:outputWidth * outputHeight * 4];
    [target getBytes:pixels.mutableBytes bytesPerRow:outputWidth * 4 fromRegion:MTLRegionMake2D(0, 0, outputWidth, outputHeight) mipmapLevel:0];
    return pixels;
}
static void color(NSData *pixels, NSInteger width, NSInteger x, NSInteger y, int red, int green, int blue) {
    const uint8_t *pixel = (const uint8_t *)pixels.bytes + (y * width + x) * 4;
    // UNORM conversion may round a half-channel in either direction by 1.
    if (abs(pixel[0] - blue) > 1 || abs(pixel[1] - green) > 1 || abs(pixel[2] - red) > 1 || pixel[3] != 255) {
        fprintf(stderr, "(%ld,%ld): BGRA %u,%u,%u,%u expected RGB %d,%d,%d\n",
            x, y, pixel[0], pixel[1], pixel[2], pixel[3], red, green, blue);
        abort();
    }
}
static void check_shader(void) {
    SKSharpRenderer *renderer = [SKSharpRenderer new];
    assert(renderer);
    // Each pixel is its own dirty tile. Ignored framebuffer alpha is zero.
    id black = image((uint8_t[]){0,0,0,0}, 1, 1);
    id white = image((uint8_t[]){255,255,255,0}, 1, 1);
    id red = image((uint8_t[]){0,0,255,0}, 1, 1);
    id green = image((uint8_t[]){0,255,0,0}, 1, 1);
    id blue = image((uint8_t[]){255,0,0,0}, 1, 1);
    NSArray *tiles = @[black, white];
    NSData *pixels = render(renderer, tiles, 2, 1, 5, 2, nil, 0, 0);
    const int fractional[] = {0, 0, 128, 255, 255};
    for (int x = 0; x < 5; ++x) color(pixels, 5, x, 1, fractional[x], fractional[x], fractional[x]);
    assert(renderer.uploadedBytes == 8);
    pixels = render(renderer, tiles, 2, 1, 4, 2, nil, 0, 0);
    for (int x = 0; x < 4; ++x) color(pixels, 4, x, 0, x < 2 ? 0 : 255, x < 2 ? 0 : 255, x < 2 ? 0 : 255);
    assert(renderer.uploadedBytes == 8); // Resizing never reuploads unchanged source pixels.
    pixels = render(renderer, @[red, white], 2, 1, 5, 2, nil, 0, 0);
    color(pixels, 5, 2, 1, 255, 128, 128);
    assert(renderer.uploadedBytes == 12); // Only the changed one-pixel tile crosses the GPU boundary.
    tiles = @[red, green, blue, white];
    pixels = render(renderer, tiles, 2, 2, 5, 5, nil, 0, 0);
    color(pixels, 5, 0, 0, 255, 0, 0);
    color(pixels, 5, 4, 0, 0, 255, 0);
    color(pixels, 5, 0, 4, 0, 0, 255);
    color(pixels, 5, 4, 4, 255, 255, 255);
    color(pixels, 5, 2, 2, 128, 128, 128); // Four-tile junction, no clamp seam.
    pixels = render(renderer, tiles, 2, 2, 1, 1, nil, 0, 0);
    color(pixels, 1, 0, 0, 128, 128, 128); // Explicit sharp fit also permits reduction.
    // Straight-alpha blue beside fully transparent green: premultiply BEFORE
    // filtering, otherwise the transparent RGB leaks a green fringe.
    id cursor = image((uint8_t[]){255,0,0,128, 0,255,0,0}, 2, 1);
    tiles = @[red, red];
    pixels = render(renderer, tiles, 2, 1, 5, 2, cursor, 0, 0);
    color(pixels, 5, 0, 0, 127, 0, 128);
    color(pixels, 5, 2, 0, 191, 0, 64);
    NSUInteger uploaded = renderer.uploadedBytes;
    pixels = render(renderer, tiles, 2, 1, 5, 2, cursor, 1, 0);
    color(pixels, 5, 0, 0, 255, 0, 0);
    color(pixels, 5, 4, 0, 127, 0, 128);
    assert(renderer.uploadedBytes == uploaded); // Cursor movement has no uploads.
    pixels = render(renderer, tiles, 2, 1, 5, 2, cursor, INT64_MIN, INT64_MAX);
    color(pixels, 5, 2, 0, 255, 0, 0);
    pixels = render(renderer, @[green], 1, 1, 3, 3, nil, 0, 0); // Modeset retires the old texture.
    color(pixels, 3, 2, 2, 0, 255, 0);
}
static NSWindow *guest_window(void) {
    for (NSWindow *window in NSApp.windows)
        if (window.isVisible && [window.title isEqualToString:@"Skopjemu — Guest display"]) return window;
    return nil;
}
static void fill_integer_tiles(void *context, int width, int height, int edge) {
    int columns = (width + edge - 1) / edge;
    int rows = (height + edge - 1) / edge;
    for (int row = 0; row < rows; ++row) {
        for (int column = 0; column < columns; ++column) {
            int tileWidth = MIN(edge, width - column * edge);
            int tileHeight = MIN(edge, height - row * edge);
            NSMutableData *data = [NSMutableData dataWithLength:tileWidth * tileHeight * 4];
            uint8_t *bytes = data.mutableBytes;
            for (int y = 0; y < tileHeight; ++y) {
                for (int x = 0; x < tileWidth; ++x) {
                    int offset = (y * tileWidth + x) * 4;
                    BOOL odd = ((column * edge + x) & 1) != 0;
                    bytes[offset] = odd ? 255 : 0;
                    bytes[offset + 1] = row * edge + y < height / 2 ? 255 : 0;
                    bytes[offset + 2] = odd ? 0 : 255;
                }
            }
            assert(sk_display_tile(context, row * columns + column, bytes, tileWidth, tileHeight) == 0);
        }
    }
}
static void check_integer_pixels(NSView *view, int scale, int originX, int originY) {
    // Render the hosted layer tree directly at physical-pixel resolution.
    NSSize size = [view convertSizeToBacking:view.bounds.size];
    CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
    CGContextRef bitmap = CGBitmapContextCreate(NULL, size.width, size.height, 8, (size_t)size.width * 4,
        space, kCGBitmapByteOrder32Little | kCGImageAlphaPremultipliedFirst);
    // renderInContext uses CoreGraphics instead of the compositor's sampling
    // filters. Select nearest explicitly and check the actual layer policy too.
    CGContextSetInterpolationQuality(bitmap, kCGInterpolationNone);
    for (CALayer *tile in view.layer.sublayers.firstObject.sublayers) {
        assert([tile.magnificationFilter isEqualToString:kCAFilterNearest]);
    }
    // Core Animation renders into a bottom-left graphics context; assertions
    // below index bitmap rows from the top, like the guest BGRA input.
    CGContextTranslateCTM(bitmap, 0, size.height);
    CGContextScaleCTM(bitmap, view.window.backingScaleFactor, -view.window.backingScaleFactor);
    [view.layer renderInContext:bitmap];
    NSData *pixels = [NSData dataWithBytes:CGBitmapContextGetData(bitmap) length:(size_t)size.width * (size_t)size.height * 4];
    color(pixels, size.width, 0, 0, 0, 0, 0);
    for (int sourceX = 0; sourceX < 320; ++sourceX) {
        for (int repeat = 0; repeat < scale; ++repeat) {
            BOOL odd = (sourceX & 1) != 0;
            color(pixels, size.width, originX + sourceX * scale + repeat, originY + 20 * scale,
                odd ? 0 : 255, 255, odd ? 255 : 0);
            color(pixels, size.width, originX + sourceX * scale + repeat, originY + 180 * scale,
                odd ? 0 : 255, 0, odd ? 255 : 0);
        }
    }
    CGContextRelease(bitmap);
    CGColorSpaceRelease(space);
}
static void check_integer(void) {
    void *context = sk_display_open(SK_DISPLAY_SCALING_INTEGER);
    NSWindow *window = guest_window();
    assert(context && window);
    NSView *view = window.contentView;
    assert(window.styleMask & NSWindowStyleMaskResizable);
    assert(sk_display_begin(context, 320, 200, 128) == 0);
    fill_integer_tiles(context, 320, 200, 128);
    CGFloat backingScale = window.backingScaleFactor;
    [window setContentSize:NSMakeSize(1000 / backingScale, 700 / backingScale)];
    [view layoutSubtreeIfNeeded];
    CALayer *scanout = view.layer.sublayers.firstObject;
    // Independent view-space expectation. A round trip through the same
    // backing-rectangle conversion as production concealed its wrong origin.
    NSRect expected = NSMakeRect(20 / backingScale, 50 / backingScale, 960 / backingScale, 600 / backingScale);
    assert(NSEqualRects(scanout.frame, expected)); // Exactly 3x, centered and visible.
    check_integer_pixels(view, 3, 20, 50);
    sk_display_discard_input(context);
    NSPoint center = NSMakePoint(500 / backingScale, 350 / backingScale);
    NSEvent *motion = [NSEvent mouseEventWithType:NSEventTypeMouseMoved
        location:[view convertPoint:center toView:nil] modifierFlags:0
        timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber
        context:nil eventNumber:0 clickCount:0 pressure:0];
    [view mouseMoved:motion];
    sk_display_event event = {0};
    assert(sk_display_next_input(context, &event) == 1);
    assert(event.kind == SK_DISPLAY_INPUT_ABSOLUTE && event.x == 16384 && event.y == 16384);
    [view viewDidChangeBackingProperties];
    [view layoutSubtreeIfNeeded];
    assert(NSEqualRects(scanout.frame, expected));
    [window setContentSize:NSMakeSize(700 / backingScale, 450 / backingScale)];
    [view layoutSubtreeIfNeeded];
    assert(NSEqualRects(scanout.frame, NSMakeRect(30 / backingScale, 25 / backingScale, 640 / backingScale, 400 / backingScale)));
    check_integer_pixels(view, 2, 30, 25);
    [window setContentSize:NSMakeSize(380 / backingScale, 260 / backingScale)];
    [view layoutSubtreeIfNeeded];
    assert(NSEqualRects(scanout.frame, NSMakeRect(30 / backingScale, 30 / backingScale, 320 / backingScale, 200 / backingScale)));
    check_integer_pixels(view, 1, 30, 30);
    // A larger guest in the same window keeps 1x and clips rather than reducing.
    assert(sk_display_begin(context, 1024, 768, 128) == 0);
    [view layoutSubtreeIfNeeded];
    assert(NSEqualRects(scanout.frame, NSMakeRect(0, 0, 1024 / backingScale, 768 / backingScale)));
    int32_t width = 0, height = 0;
    [NSThread sleepForTimeInterval:0.16]; // Exceed the native resize notification's 150-ms settling interval.
    assert(sk_display_next_size(context, &width, &height) == 0);
    sk_display_close(context);
}
static void check_sharp_window(void) {
    void *context = sk_display_open(SK_DISPLAY_SCALING_SHARP);
    NSWindow *window = guest_window();
    assert(context && window);
    uint8_t pixels[] = {0,0,255,0, 0,255,0,0, 255,0,0,0, 255,255,255,0};
    assert(sk_display_present(context, pixels, 2, 2) == 0);
    [window setContentSize:NSMakeSize(333, 200)];
    SKSharpPresenter *sharp = [window.contentView valueForKey:@"sharp"];
    CFTimeInterval deadline = CACurrentMediaTime() + 2; // Native drawable scheduling bound, in seconds.
    while (!sharp.completedFrames && CACurrentMediaTime() < deadline) {
        assert(sk_display_poll(context) == 0);
        [NSThread sleepForTimeInterval:0.005]; // Let asynchronous drawable/GPU work complete.
    }
    assert(sharp.completedFrames > 0 && !sharp.failed);
    NSView *view = window.contentView;
    CALayer *scanout = view.layer.sublayers.firstObject;
    assert(NSEqualSizes(scanout.frame.size, NSMakeSize(200, 200)));
    assert([scanout.sublayers.firstObject isKindOfClass:CAMetalLayer.class]);
    assert(scanout.sublayers.lastObject.hidden); // Cursor is composited by the shader.
    int32_t width = 0, height = 0;
    assert(sk_display_next_size(context, &width, &height) == 0);
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    assert(sk_display_poll(context) == 0);
    assert(scanout.hidden);
    // Closing immediately after another submission cannot leave guest memory
    // borrowed or make the main thread join a drawable/compositor wait.
    assert(sk_display_present(context, pixels, 2, 2) == 0);
    assert(sk_display_poll(context) == 0);
    sk_display_close(context);
}
int main(void) {
    @autoreleasepool {
        check_shader();
        check_integer();
        check_sharp_window();
        puts("Sharp GPU pixels, tile boundaries/updates, cursor alpha, integer Retina geometry and lifecycle passed");
    }
}
