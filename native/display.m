#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#import <Carbon/Carbon.h>
#import <IOKit/hidsystem/IOLLEvent.h>
#include "display.h"
#import "window_controls_objc.h"
#import "display_sharp.h"
#include "display_profile.h"
#include <limits.h>
#include <math.h>
#include <time.h>
#include <stdio.h>
#if SK_DISPLAY_SURFACE_BUFFERS
#import "surface_buffers.h"
#endif

static const int32_t maximumImageDimension = SK_DISPLAY_MAXIMUM_DIMENSION;
static const NSInteger maximumNativeTiles = 4096;
// A visible window must not freeze indefinitely if a host callback source stops.
// This is a liveness watchdog, not an assumed refresh period (250 ms = 4 Hz).
static const CFTimeInterval refreshWatchdogSeconds = 0.250;
static const double millisecondsPerSecond = 1000.0;
static const int32_t maximumRefreshWaitMs = 10; // match the frontend input budget
// Explicit scaling modes restore/clamp a resizable window in logical AppKit points.
static const NSSize defaultWindowContentSize = {1440, 900};
// Until the first scanout, reserve the portable monitor's preferred pixel size.
// Clear retains the last size, avoiding a host geometry change during reset.
static const NSSize waitingGuestPixelSize = {1024, 768};
static const CGFloat windowScreenMarginPoints = 16;
static NSString *const guestWindowFrameName = @"SkopjemuGuestDisplay";
// Reserve the physical M position, independent of the guest keyboard layout.
static const unsigned short captureShortcutKey = kVK_ANSI_M;
static const NSEventModifierFlags captureShortcutModifiers =
    NSEventModifierFlagControl | NSEventModifierFlagOption;

static NSRect fittedWindowFrame(NSWindow *window, NSSize contentSize) {
    NSScreen *screen = window.screen ?: NSScreen.mainScreen;
    NSRect availableFrame = screen ? NSInsetRect(screen.visibleFrame, windowScreenMarginPoints,
                                                 windowScreenMarginPoints) : window.frame;
    NSSize availableContent = [window contentRectForFrameRect:availableFrame].size;
    // Preserve the requested aspect ratio even on a smaller monitor. The title
    // bar belongs to the frame, so subtract it before fitting the content.
    CGFloat scale = fmin(1, fmin(availableContent.width / contentSize.width,
                               availableContent.height / contentSize.height));
    NSRect frame = [window frameRectForContentRect:NSMakeRect(0, 0,
        floor(contentSize.width * scale), floor(contentSize.height * scale))];
    frame.origin.x = NSMidX(window.frame) - frame.size.width / 2;
    frame.origin.y = NSMidY(window.frame) - frame.size.height / 2;
    frame.origin.x = fmax(NSMinX(availableFrame), fmin(frame.origin.x, NSMaxX(availableFrame) - frame.size.width));
    frame.origin.y = fmax(NSMinY(availableFrame), fmin(frame.origin.y, NSMaxY(availableFrame) - frame.size.height));
    return frame;
}

static NSRect visiblePinnedWindowFrame(NSWindow *window, NSRect frame) {
    NSScreen *screen = window.screen ?: NSScreen.mainScreen;
    if (!screen) return frame;
    NSRect available = NSInsetRect(screen.visibleFrame, windowScreenMarginPoints, windowScreenMarginPoints);
    // A larger guest mode may grow past the right/bottom screen edge. Translate
    // the frame without changing a single content pixel. If it cannot fit,
    // anchor its left/top edges so the title bar stays reachable; never shrink.
    frame.origin.x = fmax(NSMinX(available), fmin(frame.origin.x, NSMaxX(available) - frame.size.width));
    frame.origin.y = fmin(NSMaxY(available) - frame.size.height, fmax(frame.origin.y, NSMinY(available)));
    return frame;
}

@class SKDisplay;
@interface SKDisplayWindow : NSWindow
@property(nonatomic) BOOL scalingAllowed;
@property(nonatomic) int32_t scaling;
@end
@implementation SKDisplayWindow
- (NSRect)constrainFrameRect:(NSRect)frame toScreen:(NSScreen *)screen {
    NSRect constrained = [super constrainFrameRect:frame toScreen:screen];
    if (!self.scalingAllowed) {
        // NSWindow normally shrinks an oversized frame to the screen. Preserve
        // its pixel extent even then; overflow is preferable to implicit scale.
        // Keep the constrained top edge so the title bar remains reachable.
        constrained.origin.y = NSMaxY(constrained) - frame.size.height;
        constrained.size = frame.size;
    }
    return constrained;
}
@end
@interface SKDisplayView : NSView {
// Main-thread-only counters, disabled in ordinary application use. Public ivars
// let the narrow C entry points update fields without copying a struct property.
@public
    BOOL profiling;
    sk_display_statistics statistics;
    sk_display_poll_sample lastPoll;
    CGColorSpaceRef colorSpace; // one retained sRGB space for this view's image uploads
}
@property(nonatomic, strong) NSMutableArray *tiles;
@property(nonatomic) NSInteger tileEdge;
@property(nonatomic) NSInteger surfaceWidth;
@property(nonatomic) NSInteger surfaceHeight;
// ARC owns these CGImages through CF bridging, avoiding a per-upload NSImage
// wrapper. CoreGraphics retains the copied pixel provider until the image dies.
@property(nonatomic, strong) id cursorImage;
@property(nonatomic) int64_t cursorX;
@property(nonatomic) int64_t cursorY;
// A hosted tree displays the immutable copies directly. AppKit does not draw
// them into a second NSView backing bitmap (Core Animation guide, Layer Hosting).
@property(nonatomic, strong) CALayer *scanoutLayer;
@property(nonatomic, strong) CALayer *cursorLayer;
@property(nonatomic, strong) NSMutableArray<CALayer *> *tileLayers;
@property(nonatomic) BOOL layersDirty;
@property(nonatomic) BOOL geometryDirty;
@property(nonatomic) BOOL surfaceChanged;
@property(nonatomic, strong) SKSharpPresenter *sharp;
@property(nonatomic) BOOL sharpPending;
#if SK_DISPLAY_SURFACE_BUFFERS
@property(nonatomic, strong) SKSurfaceBuffers *surfaceBuffers;
@property(nonatomic, strong) CALayer *bufferLayer;
@property(nonatomic) BOOL surfaceFailed;
#endif
- (NSRect)imageRect;
- (NSRect)cursorRect;
- (void)scheduleLayerUpdate;
- (NSRect)alignedRect:(NSRect)rect;
@property(nonatomic, weak) SKDisplay *owner;
@property(nonatomic) double wheelX;
@property(nonatomic) double wheelY;
@property(nonatomic) double motionX;
@property(nonatomic) double motionY;
// Absolute guests keep their advertised device axes during host capture. Store
// a normalized position so resizing/modesetting cannot turn it into stale pixels.
@property(nonatomic) NSPoint absolutePosition;
@property(nonatomic) BOOL hasAbsolutePosition;
@property(nonatomic) BOOL captureShortcutDown;
- (void)publishAbsolutePosition;
@end
// Input storage belongs to the main thread, never to a VM worker. Overflow is
// represented by a release barrier, not an arbitrary lost key-up event.
@interface SKDisplay : NSObject <NSWindowDelegate, NSApplicationDelegate> {
    sk_display_event _events[SK_DISPLAY_INPUT_CAPACITY];
    unsigned _inputHead;
    unsigned _inputCount;
}
@property(nonatomic, strong) SKDisplayWindow *window;
@property(nonatomic, strong) SKDisplayView *view;
@property(nonatomic, strong) SKWindowControls *controls;
@property(nonatomic) NSSize pinnedGuestPixels;
@property(nonatomic) BOOL applyingPinnedSize;
- (void)pinWindowToGuest;
@property(nonatomic) BOOL closeRequested;
@property(nonatomic) BOOL relativePointer;
@property(nonatomic) BOOL inputEnabled;
@property(nonatomic) uint64_t inputGeneration;
@property(nonatomic) uint64_t clipboardGeneration;
@property(nonatomic) BOOL clipboardCopyEnabled;
@property(nonatomic) BOOL clipboardPasteEnabled;
@property(nonatomic) int32_t clipboardAction;
@property(nonatomic) BOOL captured;
// A failed reconnect remains an outstanding host resource obligation. Poll and
// final close retry it; cursor hide/unhide ownership is tracked separately.
@property(nonatomic) BOOL mouseDisconnected;
@property(nonatomic) CGPoint savedCursorPosition;
@property(nonatomic) NSTimeInterval inputNotBefore;
- (void)releaseCapture;
- (void)toggleCapture:(id)sender;
- (void)fitWindowToGuest:(id)sender;
- (void)zoomWindow:(id)sender;
- (void)toggleFullScreen:(id)sender;
- (void)inputBarrier;
- (BOOL)acceptInput:(NSEvent *)event;
@property(nonatomic) BOOL sizePending;
@property(nonatomic) NSTimeInterval sizeChangedAt;
@property(nonatomic, strong) CADisplayLink *refreshLink API_AVAILABLE(macos(14.0));
@property(nonatomic) uint64_t refreshSequence;
@property(nonatomic) BOOL hasRefreshTick;
@property(nonatomic) CFTimeInterval refreshObservedSeconds;
@property(nonatomic) CFTimeInterval refreshTargetSeconds;
- (BOOL)presentationVisible;
- (void)resetRefresh;
- (void)refresh:(CADisplayLink *)sender API_AVAILABLE(macos(14.0));
- (void)enqueue:(sk_display_event)event;
- (BOOL)nextInput:(sk_display_event *)event;
- (void)discardInput;
@end
@implementation SKDisplayView
- (instancetype)initWithFrame:(NSRect)frame {
    self = [super initWithFrame:frame];
    if (self) {
        colorSpace = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CALayer *root = [CALayer layer];
        root.geometryFlipped = YES; // AppKit matches the flipped view at the root
        root.backgroundColor = NSColor.blackColor.CGColor;
        root.opaque = YES;
        root.masksToBounds = YES; // Integer 1x overflow clips to the content area.
        self.layer = root;
        self.wantsLayer = YES;
        // geometryFlipped is relative along the hierarchy (CALayer.h). Only the
        // root flips; another flip on this child would reverse cursor/tile Y.
        self.scanoutLayer = [CALayer layer];
        self.scanoutLayer.masksToBounds = YES; // cursor cannot cover letterboxing
        [root addSublayer:self.scanoutLayer];
        self.cursorLayer = [CALayer layer];
        self.cursorLayer.minificationFilter = kCAFilterNearest;
        self.cursorLayer.magnificationFilter = kCAFilterNearest;
        [self.scanoutLayer addSublayer:self.cursorLayer];
        self.tileLayers = [NSMutableArray array];
#if SK_DISPLAY_SURFACE_BUFFERS
        self.surfaceBuffers = [SKSurfaceBuffers new];
        self.bufferLayer = [CALayer layer];
        self.bufferLayer.opaque = YES;
        self.bufferLayer.minificationFilter = kCAFilterNearest;
        self.bufferLayer.magnificationFilter = kCAFilterNearest;
        [self.scanoutLayer insertSublayer:self.bufferLayer below:self.cursorLayer];
#endif
        self.geometryDirty = YES;
    }
    return self;
}
- (void)dealloc {
    if (colorSpace) CGColorSpaceRelease(colorSpace);
}
- (BOOL)isFlipped { return YES; }
// The root layer supplies opaque black behind every scanout/letterbox pixel.
// AppKit need not redraw the ancestors underneath this view.
- (BOOL)isOpaque { return YES; }
- (BOOL)acceptsFirstResponder { return YES; }
- (BOOL)acceptsFirstMouse:(NSEvent *)event { (void)event; return YES; }
- (NSRect)imageRect {
    if (!self.surfaceWidth || !self.surfaceHeight) return NSZeroRect;
    NSSize size = NSMakeSize(self.surfaceWidth, self.surfaceHeight);
    if (!self.owner.window.scalingAllowed) {
        // This is a coordinate conversion, never bitmap resampling. Even if a
        // host changes our bounds unexpectedly, retain native pixel geometry.
        return (NSRect){NSZeroPoint, [self convertSizeFromBacking:size]};
    }
    if (self.owner.window.scaling == SK_DISPLAY_SCALING_INTEGER) {
        NSSize available = [self convertSizeToBacking:self.bounds.size];
        CGFloat multiple = fmax(1, floor(fmin(available.width / size.width, available.height / size.height)));
        NSSize imagePixels = NSMakeSize(size.width * multiple, size.height * multiple);
        NSSize insetPixels = NSMakeSize(fmax(0, floor((available.width - imagePixels.width) / 2)),
                                       fmax(0, floor((available.height - imagePixels.height) / 2)));
        // These are distances from the flipped view's top-left, not positions
        // in AppKit's backing coordinate system. Converting a rectangle with
        // these positive Y offsets can put the image above the visible view.
        // Convert sizes only, then construct the rectangle in view coordinates.
        NSSize extent = [self convertSizeFromBacking:imagePixels];
        NSSize inset = [self convertSizeFromBacking:insetPixels];
        // If even 1x cannot fit, anchor at top-left and clip; never shrink.
        return NSMakeRect(NSMinX(self.bounds) + inset.width, NSMinY(self.bounds) + inset.height,
                          extent.width, extent.height);
    }
    CGFloat scale = MIN(self.bounds.size.width / size.width, self.bounds.size.height / size.height);
    return NSMakeRect((self.bounds.size.width - size.width * scale) / 2,
        (self.bounds.size.height - size.height * scale) / 2, size.width * scale, size.height * scale);
}
- (NSRect)cursorRect {
    if (!self.cursorImage || !self.surfaceWidth) return NSZeroRect;
    NSRect image = [self imageRect];
    CGFloat scale = image.size.width / self.surfaceWidth;
    CGImageRef cursor = (__bridge CGImageRef)self.cursorImage;
    return NSMakeRect(image.origin.x + self.cursorX * scale, image.origin.y + self.cursorY * scale,
        CGImageGetWidth(cursor) * scale, CGImageGetHeight(cursor) * scale);
}
- (NSRect)alignedRect:(NSRect)rect {
    // Each shared tile edge must fall on the same backing-pixel boundary.
    // Fractional image edges otherwise acquire coverage alpha and leave dark
    // seams, even with nearest-neighbor image interpolation. Input remains in
    // logical view coordinates; snapping differs by at most half a host pixel.
    NSRect backing = [self convertRectToBacking:rect];
    CGFloat right = round(NSMaxX(backing)), bottom = round(NSMaxY(backing));
    backing.origin.x = round(backing.origin.x);
    backing.origin.y = round(backing.origin.y);
    backing.size.width = right - backing.origin.x;
    backing.size.height = bottom - backing.origin.y;
    return [self convertRectFromBacking:backing];
}
- (void)scheduleLayerUpdate {
    self.layersDirty = YES;
    self.needsLayout = YES;
}
// Update the tree only after the synchronous begin/tile/cursor batch returns.
// No run-loop or Yugolang callback occurs inside those ABI calls. An explicit
// transaction groups the replacement and disables implicit fades/motion.
- (void)layout {
    [super layout];
    BOOL pending = self.layersDirty || self.geometryDirty || self.surfaceChanged || (self.surfaceWidth && (self.sharpPending || self.sharp.pending));
#if SK_DISPLAY_SURFACE_BUFFERS
    pending = pending || self.surfaceBuffers.pending;
#endif
    if (!pending) return;
    uint64_t started = profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    if (self.surfaceChanged) {
#if !SK_DISPLAY_SURFACE_BUFFERS
        // A new surface changes slot geometry/content, not the meaning of a
        // native image layer. Reuse the common prefix rather than asking Core
        // Animation to retire and encode an entirely new tree on every modeset.
        // Shrinking (including clear) releases excess layers and their images;
        // there is no high-water cache retaining obsolete scanout storage.
        while (self.tileLayers.count > self.tiles.count) {
            [self.tileLayers.lastObject removeFromSuperlayer];
            [self.tileLayers removeLastObject];
        }
        while (!self.sharp && self.tileLayers.count < self.tiles.count) {
            CALayer *tile = [CALayer layer];
            tile.opaque = YES;
            tile.allowsEdgeAntialiasing = NO; // snapped neighboring edges must abut
            tile.minificationFilter = kCAFilterNearest;
            tile.magnificationFilter = kCAFilterNearest;
            [self.scanoutLayer insertSublayer:tile below:self.cursorLayer];
            [self.tileLayers addObject:tile];
        }
#endif
        self.geometryDirty = YES;
    }
    NSRect image = [self imageRect];
    NSRect fitted = [self alignedRect:image];
    CGFloat backingScale = self.window ? self.window.backingScaleFactor : 1;
    if (self.geometryDirty) {
        self.layer.contentsScale = backingScale;
        self.scanoutLayer.contentsScale = backingScale;
        self.scanoutLayer.frame = fitted;
    }
#if SK_DISPLAY_SURFACE_BUFFERS
    self.bufferLayer.frame = CGRectMake(0, 0, fitted.size.width, fitted.size.height);
    self.bufferLayer.contentsScale = backingScale;
    if (!self.surfaceWidth) {
        [self.surfaceBuffers clearLayer:self.bufferLayer];
    } else if ([self.surfaceBuffers submitToLayer:self.bufferLayer] == SKSurfaceFailed) {
        // A diagnostic candidate failure must be observable, never an implicit
        // switch of implementation that contaminates its measurements.
        self.surfaceFailed = YES;
    }
#else
    if (self.sharp) {
        self.sharp.layer.frame = CGRectMake(0, 0, fitted.size.width, fitted.size.height);
        self.sharp.layer.contentsScale = backingScale;
        NSSize pixels = [self convertSizeToBacking:fitted.size];
        self.sharp.layer.drawableSize = CGSizeMake(pixels.width, pixels.height);
        self.sharpPending = self.surfaceWidth && ![self.sharp submitTiles:self.tiles width:self.surfaceWidth
            height:self.surfaceHeight tileEdge:self.tileEdge cursor:self.cursorImage x:self.cursorX y:self.cursorY];
    }
    CGFloat scale = self.surfaceWidth ? image.size.width / self.surfaceWidth : 0;
    NSInteger columns = self.surfaceWidth ? (self.surfaceWidth + self.tileEdge - 1) / self.tileEdge : 1;
    for (NSUInteger index = 0; index < self.tileLayers.count; ++index) {
        CALayer *layer = self.tileLayers[index];
        id item = self.tiles[index];
        id contents = item == NSNull.null ? nil : item;
        BOOL changed = layer.contents != contents;
        if (changed) layer.contents = contents;
        if (self.geometryDirty) {
            NSInteger x = (index % columns) * self.tileEdge;
            NSInteger y = (index / columns) * self.tileEdge;
            NSInteger width = MIN(self.tileEdge, self.surfaceWidth - x);
            NSInteger height = MIN(self.tileEdge, self.surfaceHeight - y);
            NSRect rect = [self alignedRect:NSMakeRect(image.origin.x + x * scale,
                image.origin.y + y * scale, width * scale, height * scale)];
            // Snap shared edges in view/backing space before converting to the
            // clipped scanout layer's local coordinates. Adjacent tiles meet.
            rect = NSOffsetRect(rect, -fitted.origin.x, -fitted.origin.y);
            layer.frame = rect;
            layer.contentsScale = backingScale;
        }
        if (profiling && (changed || self.geometryDirty)) ++statistics.tile_updates;
    }
#endif
    self.cursorLayer.hidden = self.sharp != nil; // Sharp pass composites the cursor with the same sampling phase.
    NSRect cursor = NSOffsetRect([self cursorRect], -fitted.origin.x, -fitted.origin.y);
    BOOL cursorChanged = self.cursorLayer.contents != self.cursorImage ||
        !NSEqualRects(self.cursorLayer.frame, cursor) || self.geometryDirty;
    if (cursorChanged) {
        self.cursorLayer.contents = self.cursorImage;
        self.cursorLayer.frame = cursor;
        self.cursorLayer.contentsScale = backingScale;
        if (profiling) ++statistics.cursor_updates;
    }
    self.scanoutLayer.hidden = self.surfaceWidth == 0;
    // No explicit compositor wait/flush here. A later run-loop transaction
    // commit can still block on render-server IPC during event retrieval.
    [CATransaction commit];
    self.layersDirty = NO;
    self.geometryDirty = NO;
    self.surfaceChanged = NO;
    if (profiling) {
        statistics.layer_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - started;
        ++statistics.layer_updates;
    }
}
- (void)setFrameSize:(NSSize)size {
    [super setFrameSize:size];
    self.geometryDirty = YES;
    self.needsLayout = YES;
}
- (void)viewDidChangeBackingProperties {
    [super viewDidChangeBackingProperties];
    self.geometryDirty = YES;
    self.needsLayout = YES;
    [self.owner pinWindowToGuest];
}
- (void)keyDown:(NSEvent *)event {
    // Reserve Control-Option-M in both pointer modes. Consume both edges and
    // repeats; the barrier releases modifiers already delivered to the guest.
    NSEventModifierFlags chordMask = NSEventModifierFlagControl | NSEventModifierFlagOption |
        NSEventModifierFlagCommand | NSEventModifierFlagShift;
    if (event.keyCode == captureShortcutKey &&
        (self.captureShortcutDown || (event.modifierFlags & chordMask) == captureShortcutModifiers)) {
        if (!event.isARepeat && !self.captureShortcutDown && [self.owner acceptInput:event])
            [self.owner toggleCapture:nil];
        self.captureShortcutDown = YES;
        return;
    }
    if (![self.owner acceptInput:event]) return;
    // The guest input core owns typematic; forwarding AppKit repeat as well
    // would duplicate repeats and couple guest timing to host preferences.
    if (!event.isARepeat) [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_KEY, event.keyCode, 1, 0, 0}];
}
- (void)keyUp:(NSEvent *)event {
    if (event.keyCode == captureShortcutKey && self.captureShortcutDown) {
        self.captureShortcutDown = NO;
        return;
    }
    if (![self.owner acceptInput:event]) return;
    [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_KEY, event.keyCode, 0, 0, 0}];
}
- (BOOL)performKeyEquivalent:(NSEvent *)event {
    // Cmd-Q remains the host Quit action. Other command combinations are guest
    // keys; this also avoids AppKit's text interpretation/IME layer.
    if ((event.modifierFlags & NSEventModifierFlagCommand) &&
        [event.charactersIgnoringModifiers.lowercaseString isEqualToString:@"q"]) return NO;
    [self keyDown:event];
    return YES;
}
- (void)flagsChanged:(NSEvent *)event {
    if (![self.owner acceptInput:event]) return;
    NSUInteger mask = 0;
    switch (event.keyCode) {
    case kVK_Shift: mask = NX_DEVICELSHIFTKEYMASK; break;
    case kVK_RightShift: mask = NX_DEVICERSHIFTKEYMASK; break;
    case kVK_Control: mask = NX_DEVICELCTLKEYMASK; break;
    case kVK_RightControl: mask = NX_DEVICERCTLKEYMASK; break;
    case kVK_Option: mask = NX_DEVICELALTKEYMASK; break;
    case kVK_RightOption: mask = NX_DEVICERALTKEYMASK; break;
    case kVK_Command: mask = NX_DEVICELCMDKEYMASK; break;
    case kVK_RightCommand: mask = NX_DEVICERCMDKEYMASK; break;
    case kVK_CapsLock:
        // AppKit reports the lock-state transition, not a conventional key-up.
        // Give the guest one physical press/release per transition.
        [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_KEY, event.keyCode, 1, 0, 0}];
        [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_KEY, event.keyCode, 0, 0, 0}];
        return;
    default: return; // Fn is host-owned and not advertised
    }
    // Side-specific IOLLEvent flags distinguish releasing Left Shift while
    // Right Shift remains down; the aggregate NSEvent Shift flag cannot.
    [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_KEY, event.keyCode,
        (event.modifierFlags & mask) != 0, 0, 0}];
}
- (void)publishAbsolutePosition {
    [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_ABSOLUTE, 0, 0,
        (int32_t)lround(self.absolutePosition.x * SK_DISPLAY_COORDINATE_MAX),
        (int32_t)lround(self.absolutePosition.y * SK_DISPLAY_COORDINATE_MAX)}];
}
- (BOOL)pointer:(NSEvent *)event clamp:(BOOL)clamp {
    if (![self.owner acceptInput:event]) return NO;
    // Button events in captured mode refer to the accumulated pointer position,
    // never the hidden host cursor's fixed anchor or a button event's deltas.
    if (self.owner.relativePointer) return self.owner.captured;
    if (self.owner.captured) {
        [self publishAbsolutePosition];
        return self.owner.captured; // overflow may have released capture
    }
    NSRect image = [self imageRect];
    if (NSIsEmptyRect(image)) return NO;
    NSPoint point = [self convertPoint:event.locationInWindow fromView:nil];
    if (!clamp && !NSPointInRect(point, image)) return NO;
    self.absolutePosition = NSMakePoint(
        fmax(0, fmin(1, (point.x - image.origin.x) / image.size.width)),
        fmax(0, fmin(1, (point.y - image.origin.y) / image.size.height)));
    self.hasAbsolutePosition = YES;
    [self publishAbsolutePosition];
    return YES;
}
- (void)motion:(NSEvent *)event clamp:(BOOL)clamp {
    if (!self.owner.relativePointer && !self.owner.captured) {
        [self pointer:event clamp:clamp];
        return;
    }
    if (!self.owner.captured || ![self.owner acceptInput:event]) return;
    if (!isfinite(event.deltaX) || !isfinite(event.deltaY)) return;
    if (!self.owner.relativePointer) {
        NSRect image = [self imageRect];
        if (NSIsEmptyRect(image)) return;
        // AppKit deltas are right/down-positive host motion. Convert through
        // the fitted image's logical size, just like ordinary absolute input;
        // do not multiply by Retina scale or change the USB/virtio device mode.
        NSPoint previous = self.absolutePosition;
        self.absolutePosition = NSMakePoint(
            fmax(0, fmin(1, previous.x + event.deltaX / image.size.width)),
            fmax(0, fmin(1, previous.y + event.deltaY / image.size.height)));
        // Retain sub-coordinate fractions; clamping drops excess at an edge so
        // reversing direction responds immediately instead of unwinding it.
        if (lround(previous.x * SK_DISPLAY_COORDINATE_MAX) != lround(self.absolutePosition.x * SK_DISPLAY_COORDINATE_MAX) ||
            lround(previous.y * SK_DISPLAY_COORDINATE_MAX) != lround(self.absolutePosition.y * SK_DISPLAY_COORDINATE_MAX))
            [self publishAbsolutePosition];
        return;
    }
    // NSEvent deltaX/deltaY are host motion units, right/down positive. They
    // are not scanout pixels or raw HID counts. Preserve sub-unit trackpad
    // motion across events, without applying Retina or image-fit scaling.
    self.motionX += event.deltaX;
    self.motionY += event.deltaY;
    int32_t x = (int32_t)fmax(INT32_MIN, fmin(INT32_MAX, trunc(self.motionX)));
    int32_t y = (int32_t)fmax(INT32_MIN, fmin(INT32_MAX, trunc(self.motionY)));
    // Saturation drops excess magnitude; it must not create a delayed backlog.
    self.motionX = fmod(self.motionX, 1.0);
    self.motionY = fmod(self.motionY, 1.0);
    if (x || y) [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_RELATIVE, 0, 0, x, y}];
}
- (void)mouseMoved:(NSEvent *)event { [self motion:event clamp:NO]; }
- (void)mouseDragged:(NSEvent *)event { [self motion:event clamp:YES]; }
- (void)rightMouseDragged:(NSEvent *)event { [self mouseDragged:event]; }
- (void)otherMouseDragged:(NSEvent *)event { [self mouseDragged:event]; }
- (void)button:(NSEvent *)event down:(BOOL)down {
    if (![self.owner acceptInput:event] || (self.owner.relativePointer && !self.owner.captured)) return;
    if (event.buttonNumber > 2) return; // left/right/middle are the advertised set
    BOOL inside = [self pointer:event clamp:!down];
    if (down && !inside) return;
    // Always deliver releases, including a drag ending outside the image.
    [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_BUTTON, (int32_t)event.buttonNumber, down, 0, 0}];
}
- (void)mouseDown:(NSEvent *)event { [self button:event down:YES]; }
- (void)mouseUp:(NSEvent *)event { [self button:event down:NO]; }
- (void)rightMouseDown:(NSEvent *)event { [self button:event down:YES]; }
- (void)rightMouseUp:(NSEvent *)event { [self button:event down:NO]; }
- (void)otherMouseDown:(NSEvent *)event { [self button:event down:YES]; }
- (void)otherMouseUp:(NSEvent *)event { [self button:event down:NO]; }
- (void)scrollWheel:(NSEvent *)event {
    if (![self.owner acceptInput:event] || (self.owner.relativePointer && !self.owner.captured)) return;
    NSRect image = [self imageRect];
    if (!self.owner.captured && (NSIsEmptyRect(image) ||
        !NSPointInRect([self convertPoint:event.locationInWindow fromView:nil], image))) return;
    // Precise trackpad deltas are in points; ordinary wheel deltas are detents.
    // Accumulate fractional motion so slow scrolling does not disappear.
    const double pointsPerDetent = 40; // local scroll-sensitivity policy
    double divisor = event.hasPreciseScrollingDeltas ? pointsPerDetent : 1;
    self.wheelX -= event.scrollingDeltaX / divisor; // AppKit left -> evdev right
    self.wheelY += event.scrollingDeltaY / divisor; // logical up is positive
    int32_t x = (int32_t)fmax(INT32_MIN, fmin(INT32_MAX, trunc(self.wheelX)));
    int32_t y = (int32_t)fmax(INT32_MIN, fmin(INT32_MAX, trunc(self.wheelY)));
    self.wheelX -= x;
    self.wheelY -= y;
    if (x || y) [self.owner enqueue:(sk_display_event){SK_DISPLAY_INPUT_SCROLL, 0, 0, x, y}];
}
@end
@implementation SKDisplay
- (BOOL)acceptInput:(NSEvent *)event {
    // AppKit can retain events across a session barrier. Queued old motion or
    // key presses must not reappear after capture/resume. NSEvent.timestamp and
    // systemUptime share seconds since boot (NSEvent.h / NSProcessInfo.h).
    return self.inputEnabled && !self.controls.serialActive && event.timestamp >= self.inputNotBefore;
}
- (void)updateCaptureTitle {
    if (self.captured) self.window.title = @"Skopjemu — Mouse captured (Control-Option-M releases)";
    else if (self.relativePointer) self.window.title = @"Skopjemu — Control-Option-M captures mouse";
    else self.window.title = @"Skopjemu — Guest display";
}
- (void)releaseCapture {
    if (!self.captured && !self.mouseDisconnected) return;
    // CGRemoteOperation.h: association affects host cursor routing, not guest
    // input. Balance precisely one hide per successful capture, on every exit.
    CGError result = CGAssociateMouseAndMouseCursorPosition(true);
    self.mouseDisconnected = result != kCGErrorSuccess;
    if (self.captured) {
        if (result != kCGErrorSuccess) fprintf(stderr, "could not restore mouse association; will retry: %d\n", (int)result);
        CGError warp = CGWarpMouseCursorPosition(self.savedCursorPosition);
        if (warp != kCGErrorSuccess) fprintf(stderr, "could not restore cursor position: %d\n", (int)warp);
        [NSCursor unhide];
    }
    self.captured = NO;
    [self updateCaptureTitle];
}
- (void)inputBarrier {
    [self discardInput];
    [self enqueue:(sk_display_event){SK_DISPLAY_INPUT_RELEASE, 0, 0, 0, 0}];
}
- (void)toggleCapture:(id)sender {
    (void)sender;
    if (self.captured) { [self inputBarrier]; return; }
    if (self.closeRequested || !self.inputEnabled || !NSApp.active ||
        !self.window.isKeyWindow || ![self presentationVisible] ||
        NSIsEmptyRect([self.view imageRect])) return;
    [self inputBarrier];
    if (self.mouseDisconnected) return; // do not acquire over an unrestored capture
    // AppKit global coordinates originate at the main display's lower left;
    // Quartz cursor coordinates originate at its upper left, also on multi-
    // display desktops. Anchor inside the image so local mouse events continue
    // arriving when the mouse is disassociated; no global event tap is needed.
    CGFloat mainHeight = CGDisplayBounds(CGMainDisplayID()).size.height;
    NSPoint original = NSEvent.mouseLocation;
    self.savedCursorPosition = CGPointMake(original.x, mainHeight - original.y);
    NSRect image = [self.view imageRect];
    NSPoint center = [self.view convertPoint:NSMakePoint(NSMidX(image), NSMidY(image)) toView:nil];
    center = [self.window convertPointToScreen:center];
    CGError result = CGWarpMouseCursorPosition(CGPointMake(center.x, mainHeight - center.y));
    if (result == kCGErrorSuccess) result = CGAssociateMouseAndMouseCursorPosition(false);
    if (result != kCGErrorSuccess) {
        (void)CGWarpMouseCursorPosition(self.savedCursorPosition);
        fprintf(stderr, "could not capture pointer: %d\n", (int)result);
        return;
    }
    [NSCursor hide];
    self.mouseDisconnected = YES;
    self.captured = YES;
    self.view.motionX = 0;
    self.view.motionY = 0;
    if (!self.view.hasAbsolutePosition) {
        // A menu-initiated capture may precede any pointer event in the image.
        // Start at the center then; otherwise retain the last absolute position.
        self.view.absolutePosition = NSMakePoint(0.5, 0.5);
        self.view.hasAbsolutePosition = YES;
    }
    self.inputNotBefore = NSProcessInfo.processInfo.systemUptime;
    [self updateCaptureTitle];
}
- (BOOL)validateMenuItem:(NSMenuItem *)item {
    if (item.action == @selector(copyFromGuest:)) return self.clipboardCopyEnabled && !self.closeRequested;
    if (item.action == @selector(pasteToGuest:)) return self.clipboardPasteEnabled && !self.closeRequested;
    if (item.action == @selector(toggleCapture:)) {
        item.title = self.captured ? @"Release Mouse" : @"Capture Mouse";
        return self.captured || (!self.closeRequested && self.inputEnabled && NSApp.active &&
            self.window.isKeyWindow && [self presentationVisible] && !NSIsEmptyRect([self.view imageRect]));
    }
    BOOL fullScreen = (self.window.styleMask & NSWindowStyleMaskFullScreen) != 0;
    if (item.action == @selector(fitWindowToGuest:))
        return !self.controls.serialActive && self.window.scalingAllowed && !fullScreen &&
            self.view.surfaceWidth > 0 && self.view.surfaceHeight > 0;
    if (item.action == @selector(zoomWindow:)) return !self.controls.serialActive && self.window.scalingAllowed && !fullScreen;
    if (item.action == @selector(toggleFullScreen:)) {
        item.title = fullScreen ? @"Exit Full Screen" : @"Enter Full Screen";
        return !self.controls.serialActive && self.window.scalingAllowed;
    }
    return YES;
}
- (void)copyFromGuest:(id)sender {
    if (self.clipboardCopyEnabled) self.clipboardAction = SK_DISPLAY_CLIPBOARD_COPY;
}
- (void)pasteToGuest:(id)sender {
    if (self.clipboardPasteEnabled) self.clipboardAction = SK_DISPLAY_CLIPBOARD_PASTE;
}
- (void)pinWindowToGuest {
    if (self.window.scalingAllowed || self.applyingPinnedSize || !self.view || self.controls.serialActive) return;
    self.applyingPinnedSize = YES;
    NSSize contentSize = [self.view convertSizeFromBacking:self.pinnedGuestPixels];
    // AppKit rounds a top-level frame to whole logical points. Round outward
    // deliberately so an odd guest extent on Retina keeps every source pixel;
    // imageRect stays exactly 1:1, leaving at most one black backing pixel at
    // the right/bottom on a 2x display. Never stretch to fill that host padding.
    contentSize.width = ceil(contentSize.width);
    contentSize.height = ceil(contentSize.height);
    // Constraints block drag/tiling/zoom. The explicit frame update also covers
    // a guest modeset and a move between screens with different backing scales.
    self.window.contentMinSize = contentSize;
    self.window.contentMaxSize = contentSize;
    NSRect previous = self.window.frame;
    NSRect frame = [self.window frameRectForContentRect:(NSRect){NSZeroPoint, contentSize}];
    frame.origin = NSMakePoint(previous.origin.x, NSMaxY(previous) - frame.size.height);
    frame = visiblePinnedWindowFrame(self.window, frame);
    if (!NSEqualRects(previous, frame)) {
        [self inputBarrier];
        [self.window setFrame:frame display:YES];
    }
    self.sizePending = NO; // host geometry must never feed back into a guest mode
    self.applyingPinnedSize = NO;
}
- (void)fitWindowToGuest:(id)sender {
    (void)sender;
    if (!self.window.scalingAllowed || self.view.surfaceWidth <= 0 || self.view.surfaceHeight <= 0 ||
        (self.window.styleMask & NSWindowStyleMaskFullScreen)) return;
    // One guest pixel per logical point when it fits, otherwise fit the whole
    // image to the available screen. This changes host geometry only; guest
    // mode requests continue through the existing settled-size ABI.
    [self inputBarrier];
    NSSize size = NSMakeSize(self.view.surfaceWidth, self.view.surfaceHeight);
    [self.window setFrame:fittedWindowFrame(self.window, size) display:YES];
}
- (void)zoomWindow:(id)sender {
    if (!self.window.scalingAllowed) return;
    [self inputBarrier];
    [self.window zoom:sender];
}
- (void)toggleFullScreen:(id)sender {
    if (!self.window.scalingAllowed) return;
    [self inputBarrier];
    [self.window toggleFullScreen:sender];
}
- (void)applicationDidResignActive:(NSNotification *)notification {
    (void)notification;
    [self inputBarrier];
}
- (void)windowDidMiniaturize:(NSNotification *)notification {
    (void)notification;
    [self inputBarrier];
}
- (BOOL)presentationVisible {
    return !self.controls.serialActive && self.window.isVisible && !self.window.isMiniaturized && !NSApp.hidden &&
        self.window.screen && !self.view.isHiddenOrHasHiddenAncestor &&
        (self.window.occlusionState & NSWindowOcclusionStateVisible);
}
- (void)resetRefresh {
    // Never reset the sequence: a consumer may have missed a visibility/screen
    // transition, just as it can miss intermediate display snapshots.
    self.hasRefreshTick = NO;
    self.refreshTargetSeconds = 0;
    self.refreshObservedSeconds = CACurrentMediaTime();
}
- (void)refresh:(CADisplayLink *)sender {
    if (![self presentationVisible]) return;
    // Callback runs only on the main run loop. Publish metadata, never call
    // back into Yugolang or touch guest state while AppKit dispatch is active.
    self.refreshSequence += 1;
    self.hasRefreshTick = YES;
    self.refreshObservedSeconds = CACurrentMediaTime();
    self.refreshTargetSeconds = sender.targetTimestamp;
}
- (void)windowDidChangeScreen:(NSNotification *)notification {
    (void)notification;
    // NSView's display link follows its screen automatically (macOS 14 SDK,
    // NSView(NSDisplayLink)); discard any token earned on the previous screen.
    [self resetRefresh];
    [self pinWindowToGuest];
}
- (void)windowDidChangeOcclusionState:(NSNotification *)notification {
    (void)notification;
    [self resetRefresh];
}
- (void)discardInput {
    [self releaseCapture];
    self.inputNotBefore = NSProcessInfo.processInfo.systemUptime;
    self.view.motionX = 0;
    self.view.motionY = 0;
    self.view.captureShortcutDown = NO;
    _inputHead = 0;
    _inputCount = 0;
    self.view.wheelX = 0;
    self.view.wheelY = 0;
}
- (void)enqueue:(sk_display_event)event {
    if (_inputCount == SK_DISPLAY_INPUT_CAPACITY) {
        [self discardInput];
        event = (sk_display_event){SK_DISPLAY_INPUT_RELEASE, 0, 0, 0, 0};
    }
    _events[(_inputHead + _inputCount) % SK_DISPLAY_INPUT_CAPACITY] = event;
    ++_inputCount;
}
- (BOOL)nextInput:(sk_display_event *)event {
    if (!_inputCount) return NO;
    *event = _events[_inputHead];
    _inputHead = (_inputHead + 1) % SK_DISPLAY_INPUT_CAPACITY;
    --_inputCount;
    return YES;
}
- (void)windowDidResignKey:(NSNotification *)notification {
    (void)notification;
    [self inputBarrier];
}
- (void)windowDidResize:(NSNotification *)notification {
    (void)notification;
    if (self.controls.serialActive) return;
    // The hidden host cursor must stay anchored inside the image. A native
    // geometry change can move that anchor outside it, so release immediately.
    if (self.captured) [self inputBarrier];
    if (!self.window.scalingAllowed) {
        [self pinWindowToGuest];
        return;
    }
    self.sizePending = YES;
    self.sizeChangedAt = NSProcessInfo.processInfo.systemUptime;
}
- (void)windowDidMove:(NSNotification *)notification {
    (void)notification;
    if (self.captured) [self inputBarrier];
}
- (BOOL)windowShouldClose:(NSWindow *)sender {
    (void)sender;
    [self inputBarrier];
    self.closeRequested = YES;
    // Yugo stops/joins the worker before destroying the native window.
    return NO;
}
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    (void)sender;
    [self inputBarrier];
    self.closeRequested = YES;
    return NSTerminateCancel;
}
@end

void *sk_display_open(int32_t scaling) {
    if (![NSThread isMainThread] ||
        (scaling < SK_DISPLAY_SCALING_NONE || scaling > SK_DISPLAY_SCALING_INTEGER)) return NULL;
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        SKDisplay *display = [SKDisplay new];
        display.inputEnabled = YES; // standalone ABI clients default to absolute input
        display.pinnedGuestPixels = waitingGuestPixelSize;
        BOOL scalingAllowed = scaling != SK_DISPLAY_SCALING_NONE;
        NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                                  NSWindowStyleMaskMiniaturizable;
        if (scalingAllowed) style |= NSWindowStyleMaskResizable;
        display.window = [[SKDisplayWindow alloc] initWithContentRect:(NSRect){NSZeroPoint, defaultWindowContentSize}
            styleMask:style
            backing:NSBackingStoreBuffered defer:NO];
        if (!display.window) return NULL;
        display.window.scalingAllowed = scalingAllowed;
        display.window.scaling = scaling;
        display.window.releasedWhenClosed = NO;
        display.window.title = @"Skopjemu — Guest display";
        display.window.collectionBehavior = scalingAllowed ? NSWindowCollectionBehaviorFullScreenPrimary :
            NSWindowCollectionBehaviorFullScreenNone;
        if (!scalingAllowed) [display.window standardWindowButton:NSWindowZoomButton].enabled = NO;
        // Frame bytes are sRGB. Give the window backing the same explicit space;
        // ColorSync still converts that backing to the actual monitor profile.
        display.window.colorSpace = NSColorSpace.sRGBColorSpace;
        display.window.delegate = display;
        display.view = [[SKDisplayView alloc] initWithFrame:display.window.contentView.bounds];
        display.view.owner = display;
        if (scaling == SK_DISPLAY_SCALING_SHARP) {
#if SK_DISPLAY_SURFACE_BUFFERS
            // The opt-in transport benchmark measures nearest IOSurface layers.
            // It must not silently benchmark an unrelated Metal presenter.
            [display.window close];
            return NULL;
#else
            display.view.sharp = [SKSharpPresenter new];
            if (!display.view.sharp) { [display.window close]; return NULL; }
            [display.view.scanoutLayer insertSublayer:display.view.sharp.layer below:display.view.cursorLayer];
#endif
        }
        display.view.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        display.window.contentView = display.view;
        display.window.acceptsMouseMovedEvents = YES;
        [display.window makeFirstResponder:display.view];
        app.delegate = display;
        NSMenu *menu = [NSMenu new];
        NSMenuItem *application = [NSMenuItem new];
        [menu addItem:application];
        NSMenu *commands = [NSMenu new];
        [commands addItemWithTitle:@"Quit Skopjemu" action:@selector(terminate:) keyEquivalent:@"q"];
        application.submenu = commands;
        NSMenuItem *editItem = [[NSMenuItem alloc] initWithTitle:@"Edit" action:NULL keyEquivalent:@""];
        NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
        // No shortcuts: ordinary Copy/Paste keys still belong to the guest.
        NSMenuItem *copy = [editMenu addItemWithTitle:@"Copy from Guest" action:@selector(copyFromGuest:) keyEquivalent:@""];
        copy.target = display;
        NSMenuItem *paste = [editMenu addItemWithTitle:@"Paste to Guest" action:@selector(pasteToGuest:) keyEquivalent:@""];
        paste.target = display;
        editItem.submenu = editMenu;
        [menu addItem:editItem];
        NSMenuItem *viewItem = [[NSMenuItem alloc] initWithTitle:@"View" action:NULL keyEquivalent:@""];
        NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"View"];
        NSMenuItem *capture = [viewMenu addItemWithTitle:@"Capture Mouse"
            action:@selector(toggleCapture:) keyEquivalent:@"m"];
        capture.keyEquivalentModifierMask = captureShortcutModifiers;
        capture.target = display;
        [viewMenu addItem:[NSMenuItem separatorItem]];
        // Mouse-accessible host controls intentionally have no key equivalents:
        // Command shortcuts (other than Quit) remain available to the guest.
        NSMenuItem *fit = [viewMenu addItemWithTitle:@"Fit Window to Guest"
            action:@selector(fitWindowToGuest:) keyEquivalent:@""];
        fit.target = display;
        NSMenuItem *zoom = [viewMenu addItemWithTitle:@"Zoom Window"
            action:@selector(zoomWindow:) keyEquivalent:@""];
        zoom.target = display;
        [viewMenu addItem:[NSMenuItem separatorItem]];
        NSMenuItem *fullScreen = [viewMenu addItemWithTitle:@"Enter Full Screen"
            action:@selector(toggleFullScreen:) keyEquivalent:@""];
        fullScreen.target = display;
        viewItem.submenu = viewMenu;
        [menu addItem:viewItem];
        __weak SKDisplay *weakDisplay = display;
        display.controls = [[SKWindowControls alloc] initWithWindow:display.window graphics:display.view
            focus:display.view menu:menu before:^{
                [weakDisplay inputBarrier];
                weakDisplay.sizePending = NO;
            } after:^{
                [weakDisplay resetRefresh];
                [weakDisplay pinWindowToGuest];
            }];
        app.mainMenu = menu;
        // AppKit may ignore window controls until finishLaunching completes.
        [app finishLaunching];
        [display pinWindowToGuest];
        [display.window center];
        // Restore only host geometry, never a guest mode. Clamp a saved frame
        // when its monitor disappeared or became smaller. AppKit's autosave
        // stores subsequent moves/resizes in this application's preferences.
        if (scalingAllowed) {
            [display.window setFrameUsingName:guestWindowFrameName];
            NSSize contentSize = display.window.contentView.bounds.size;
            [display.window setFrame:fittedWindowFrame(display.window, contentSize) display:NO];
            [display.window setFrameAutosaveName:guestWindowFrameName];
        }
        [display.window makeKeyAndOrderFront:nil];
        [app activateIgnoringOtherApps:YES];
        // Preserve the default guest mode at initial open. Only a subsequent
        // window resize requests a different monitor size, avoiding a boot race.
        display.sizePending = NO;
        [display resetRefresh];
        if (@available(macOS 14.0, *)) {
            display.refreshLink = [display.view displayLinkWithTarget:display selector:@selector(refresh:)];
            // Keep the OS-selected cadence instead of assuming a 60/120 Hz
            // monitor. Common modes also cover AppKit's native tracking loops.
            [display.refreshLink addToRunLoop:NSRunLoop.mainRunLoop forMode:NSRunLoopCommonModes];
        }
        return (__bridge_retained void *)display;
    }
}
void *sk_display_controls(void *context) {
    return (__bridge void *)((__bridge SKDisplay *)context).controls;
}
int32_t sk_display_next_size(void *context, int32_t *width, int32_t *height) {
    if (!context || !width || !height || ![NSThread isMainThread]) return 0;
    SKDisplay *display = (__bridge SKDisplay *)context;
    if (display.window.scaling != SK_DISPLAY_SCALING_FIT) return 0;
    // Sharp/integer are presentation-only. A host resize must not erase their
    // scale choice by requesting a new guest framebuffer of the window's size.
    // Coalesce a drag and wait briefly for layout to settle. No queue grows with
    // resize events; this does not delay input, close, or the VM worker.
    const NSTimeInterval settleSeconds = 0.15;
    if (!display.sizePending || display.view.inLiveResize ||
        NSProcessInfo.processInfo.systemUptime - display.sizeChangedAt < settleSeconds) return 0;
    NSSize size = display.view.bounds.size;
    *width = (int32_t)fmax(0, fmin(INT32_MAX, floor(size.width)));
    *height = (int32_t)fmax(0, fmin(INT32_MAX, floor(size.height)));
    display.sizePending = NO;
    return 1;
}
int32_t sk_display_next_input(void *context, sk_display_event *event) {
    if (!context || !event || ![NSThread isMainThread]) return 0;
    return [(__bridge SKDisplay *)context nextInput:event] ? 1 : 0;
}
void sk_display_input_state(void *context, int32_t relative, int32_t enabled, uint64_t generation) {
    if (!context || ![NSThread isMainThread]) return;
    @autoreleasepool {
        SKDisplay *display = (__bridge SKDisplay *)context;
        if (display.relativePointer == (relative != 0) && display.inputEnabled == (enabled != 0) &&
            display.inputGeneration == generation) return;
        [display discardInput]; // session already owns the matching guest barrier
        display.relativePointer = relative != 0;
        display.inputEnabled = enabled != 0;
        display.inputGeneration = generation;
        [display updateCaptureTitle];
    }
}
void sk_display_discard_input(void *context) {
    if (!context || ![NSThread isMainThread]) return;
    [(__bridge SKDisplay *)context discardInput];
}
void sk_display_close(void *context) {
    if (!context) return;
    @autoreleasepool {
        SKDisplay *display = (__bridge_transfer SKDisplay *)context;
        [display discardInput];
        if (display.mouseDisconnected) fprintf(stderr, "mouse association still unavailable at display close\n");
        // CADisplayLink and its run loop retain the target. Invalidate before
        // releasing the window/owner to break that cycle and prevent callbacks
        // after the Yugo presenter has been destroyed (CADisplayLink.invalidate).
        if (@available(macOS 14.0, *)) {
            [display.refreshLink invalidate];
            display.refreshLink = nil;
        }
        display.window.delegate = nil;
        if (NSApp.delegate == display) NSApp.delegate = nil;
        [display.window close];
    }
}
int32_t sk_application_set_icon(const uint8_t *image, int32_t count) {
    if (!image || count <= 0 || ![NSThread isMainThread]) return 0;
    @autoreleasepool {
        // Copy rather than wrap the caller's bytes: NSImage may keep its data
        // and decode representations later, after this call has returned.
        NSData *encoded = [NSData dataWithBytes:image length:(size_t)count];
        // initWithData: returns nil when no representation reads the bytes;
        // isValid rejects an image that would leave the Dock tile empty.
        NSImage *icon = [[NSImage alloc] initWithData:encoded];
        if (!icon || !icon.isValid) return 0;
        // Changes only this running process's Dock tile and application
        // switcher entry; Finder's icon for the executable file is unaffected.
        [NSApplication sharedApplication].applicationIconImage = icon;
        return 1;
    }
}
// Copy ownership is established before returning to Yugo. The bridge only
// presents host-owned images; it knows no resources, guest addresses or queues.
static CGImageRef copiedImage(SKDisplayView *view, const uint8_t *pixels, int32_t width, int32_t height, BOOL alpha) {
    uint64_t started = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
    if (!pixels || width <= 0 || height <= 0 || width > maximumImageDimension || height > maximumImageDimension) return NULL;
    CFDataRef data = CFDataCreate(kCFAllocatorDefault, pixels, (CFIndex)width * height * 4);
    if (!data) return NULL;
    CGDataProviderRef provider = CGDataProviderCreateWithCFData(data);
    CGColorSpaceRef color = view->colorSpace;
    if (!provider || !color) {
        if (provider) CGDataProviderRelease(provider);
        CFRelease(data);
        return NULL;
    }
    // Little-endian FIRST means BGRA bytes. Cursor input is straight alpha;
    // scanout's fourth byte is ignored. CoreGraphics owns blending/presentation.
    CGBitmapInfo format = kCGBitmapByteOrder32Little | (alpha ? kCGImageAlphaFirst : kCGImageAlphaNoneSkipFirst);
    CGImageRef image = CGImageCreate(width, height, 8, 32, (size_t)width * 4,
        color, format, provider, NULL, false, kCGRenderingIntentDefault);
    CGDataProviderRelease(provider);
    CFRelease(data);
    if (view->profiling && image) {
        view->statistics.image_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - started;
        ++view->statistics.images;
    }
    return image; // caller transfers this owned reference into an ARC container
}
int32_t sk_display_begin(void *context, int32_t width, int32_t height, int32_t tileEdge) {
    // Defensive ABI limits match the current bounded CPU-surface profile. The
    // tile edge is supplied by the portable layer, not a guest wire constant.
    if (!context || ![NSThread isMainThread] || width <= 0 || height <= 0 ||
        width > maximumImageDimension || height > maximumImageDimension ||
        tileEdge <= 0 || tileEdge > maximumImageDimension) return -1;
    NSInteger count = ((width + tileEdge - 1) / tileEdge) * ((height + tileEdge - 1) / tileEdge);
    if (count > maximumNativeTiles) return -1;
    @autoreleasepool {
        SKDisplay *display = (__bridge SKDisplay *)context;
#if SK_DISPLAY_SURFACE_BUFFERS
        if (![display.view.surfaceBuffers beginWidth:width height:height]) return -1;
#endif
        display.view.surfaceWidth = width;
        display.view.surfaceHeight = height;
        display.view.tileEdge = tileEdge;
        display.view.tiles = [NSMutableArray arrayWithCapacity:count];
        for (NSInteger i = 0; i < count; ++i) [display.view.tiles addObject:NSNull.null];
        display.view.surfaceChanged = YES;
        display.view.needsLayout = YES;
        display.pinnedGuestPixels = NSMakeSize(width, height);
        [display pinWindowToGuest];
        return 0;
    }
}
int32_t sk_display_tile(void *context, int32_t index, const uint8_t *pixels, int32_t width, int32_t height) {
    if (!context || ![NSThread isMainThread]) return -1;
    @autoreleasepool {
        SKDisplayView *view = [(__bridge SKDisplay *)context view];
        if (index < 0 || index >= (NSInteger)view.tiles.count || !view.surfaceWidth) return -1;
        NSInteger columns = (view.surfaceWidth + view.tileEdge - 1) / view.tileEdge;
        NSInteger x = index % columns * view.tileEdge, y = index / columns * view.tileEdge;
        if (width != MIN(view.tileEdge, view.surfaceWidth - x) ||
            height != MIN(view.tileEdge, view.surfaceHeight - y)) return -1;
#if SK_DISPLAY_SURFACE_BUFFERS
        if (![view.surfaceBuffers copyPixels:pixels x:x y:y width:width height:height]) return -1;
#else
        CGImageRef image = copiedImage(view, pixels, width, height, NO);
        if (!image) return -1;
        view.tiles[index] = CFBridgingRelease(image);
#endif
        [view scheduleLayerUpdate];
        return 0;
    }
}
int32_t sk_display_cursor(void *context, const uint8_t *pixels, int32_t width, int32_t height) {
    if (!context || ![NSThread isMainThread]) return -1;
    @autoreleasepool {
        SKDisplayView *view = [(__bridge SKDisplay *)context view];
        CGImageRef image = pixels ? copiedImage(view, pixels, width, height, YES) : NULL;
        if (pixels && !image) return -1;
        view.cursorImage = CFBridgingRelease(image);
        [view scheduleLayerUpdate];
        return 0;
    }
}
void sk_display_move_cursor(void *context, int64_t x, int64_t y) {
    if (!context || ![NSThread isMainThread]) return;
    SKDisplayView *view = [(__bridge SKDisplay *)context view];
    view.cursorX = x;
    view.cursorY = y;
    [view scheduleLayerUpdate];
}
int32_t sk_display_present(void *context, const uint8_t *pixels, int32_t width, int32_t height) {
    if (!context || ![NSThread isMainThread]) return -1;
    if (!pixels) {
        SKDisplay *display = (__bridge SKDisplay *)context;
        if (display.captured) [display inputBarrier];
        SKDisplayView *view = display.view;
        view.tiles = nil;
        view.surfaceWidth = 0;
        view.surfaceHeight = 0;
        view.hasAbsolutePosition = NO;
        view.cursorImage = nil;
        view.surfaceChanged = YES;
        view.needsLayout = YES;
        return 0;
    }
    // Whole-image convenience used by native acceptance; production supplies
    // independently revisioned tiles through begin/tile and a separate cursor.
    if (sk_display_begin(context, width, height, MAX(width, height)) != 0) return -1;
    return sk_display_tile(context, 0, pixels, width, height);
}
void sk_display_get_timing(void *context, sk_display_timing *timing) {
    if (!timing) return;
    *timing = (sk_display_timing){.mode = SK_DISPLAY_TIMING_TIMER, .wait_ms = maximumRefreshWaitMs};
    if (!context || ![NSThread isMainThread]) return;
    // Yugo has no ambient Objective-C autorelease pool. Keep temporary AppKit
    // objects created while querying visibility/screen state within this call.
    @autoreleasepool {
        SKDisplay *display = (__bridge SKDisplay *)context;
        if (![display presentationVisible]) {
            [display resetRefresh];
            timing->mode = SK_DISPLAY_TIMING_SUSPENDED;
            return;
        }
        if (@available(macOS 14.0, *)) {
            if (!display.refreshLink) return;
        } else { return; }
        CFTimeInterval now = CACurrentMediaTime();
        if (now - display.refreshObservedSeconds >= refreshWatchdogSeconds) return;
        timing->mode = SK_DISPLAY_TIMING_REFRESH;
        timing->has_tick = display.hasRefreshTick ? 1 : 0;
        timing->sequence = display.refreshSequence;
        if (display.hasRefreshTick) {
            // Core Animation timestamps stay in this boundary. Translate the next
            // target to a relative wait, rejecting stale/invalid targets and never
            // busy-spinning on a deadline that has already passed. A pending token
            // can still make Yugo choose zero wait until it has sampled the mailbox.
            double remainingMs = ceil((display.refreshTargetSeconds - now) * millisecondsPerSecond);
            timing->wait_ms = isfinite(remainingMs) ? (int32_t)fmax(1, fmin(maximumRefreshWaitMs, remainingMs)) : 1;
        }
    }
}
int32_t sk_display_poll(void *context) {
    if (!context || ![NSThread isMainThread]) return 1;
    SKDisplay *display = (__bridge SKDisplay *)context;
    SKDisplayView *view = display.view;
    if (!display.captured && display.mouseDisconnected) [display releaseCapture];
    if (display.captured && (!NSApp.active || !display.window.isKeyWindow || ![display presentationVisible]))
        [display inputBarrier];
    uint64_t started = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
    sk_display_poll_sample sample = {0};
    uint64_t cleanupStarted = 0;
    uint64_t layersBefore = view->statistics.layer_updates;
    uint64_t tilesBefore = view->statistics.tile_updates;
    @autoreleasepool {
#if SK_DISPLAY_SURFACE_BUFFERS
        // Busy submission retains one latest staging image. Retry on future
        // polls without a spin, sleep, extra surface, or queue of old frames.
        if (view.surfaceBuffers.pending) view.needsLayout = YES;
#endif
        if (view.surfaceWidth && (view.sharpPending || view.sharp.pending)) view.needsLayout = YES;
        [view layoutSubtreeIfNeeded];
        uint64_t dispatchStarted = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
        if (view->profiling) sample.layout_ns = dispatchStarted - started;
        // Bounds event count, not elapsed time: retrieval runs CA observers,
        // and sendEvent may enter AppKit tracking loops (for example live resize).
        const unsigned event_budget = 64;
        for (unsigned i = 0; i < event_budget; ++i) {
            uint64_t retrieving = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
            NSEvent *event = [NSApp nextEventMatchingMask:NSEventMaskAny untilDate:[NSDate distantPast]
                inMode:NSDefaultRunLoopMode dequeue:YES];
            uint64_t retrieved = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
            if (view->profiling) sample.retrieve_ns += retrieved - retrieving;
            if (!event) break;
            [NSApp sendEvent:event];
            if (view->profiling) {
                sample.send_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - retrieved;
                ++sample.events;
                ++view->statistics.events;
            }
        }
        uint64_t dispatched = view->profiling ? clock_gettime_nsec_np(CLOCK_UPTIME_RAW) : 0;
        [NSApp updateWindows];
        if (view->profiling) {
            view->statistics.dispatch_ns += dispatched - dispatchStarted;
            sample.update_ns = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - dispatched;
            view->statistics.update_ns += sample.update_ns;
            cleanupStarted = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        }
    }
    if (view->profiling) {
        uint64_t finished = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        uint64_t elapsed = finished - started;
        view->statistics.poll_ns += elapsed;
        view->statistics.max_poll_ns = MAX(view->statistics.max_poll_ns, elapsed);
        ++view->statistics.polls;
        sample.sequence = view->statistics.polls;
        sample.started_ns = started;
        sample.total_ns = elapsed;
        sample.cleanup_ns = finished - cleanupStarted;
        sample.layer_updates = view->statistics.layer_updates - layersBefore;
        sample.tile_updates = view->statistics.tile_updates - tilesBefore;
        view->lastPoll = sample;
    }
#if SK_DISPLAY_SURFACE_BUFFERS
    if (view.surfaceFailed) {
        fprintf(stderr, "experimental IOSurface submission failed\n");
        return 1;
    }
#endif
    if (view.sharp.failed) {
        fprintf(stderr, "sharp display GPU presentation failed\n");
        return 1;
    }
    return display.closeRequested ? 1 : 0;
}
void sk_display_get_buffer_statistics(void *context, sk_display_buffer_statistics *statistics) {
    if (!statistics) return;
    *statistics = (sk_display_buffer_statistics){0};
#if SK_DISPLAY_SURFACE_BUFFERS
    if (!context || ![NSThread isMainThread]) return;
    *statistics = [(__bridge SKDisplay *)context view].surfaceBuffers.statistics;
#else
    (void)context;
#endif
}
void sk_display_profile(void *context, int32_t enabled) {
    if (!context || ![NSThread isMainThread]) return;
    SKDisplayView *view = [(__bridge SKDisplay *)context view];
    view->profiling = enabled != 0;
    if (enabled) {
        view->statistics = (sk_display_statistics){0};
        view->lastPoll = (sk_display_poll_sample){0};
    }
}
void sk_display_get_last_poll(void *context, sk_display_poll_sample *sample) {
    if (!sample) return;
    *sample = (sk_display_poll_sample){0};
    if (!context || ![NSThread isMainThread]) return;
    *sample = [(__bridge SKDisplay *)context view]->lastPoll;
}
void sk_display_get_statistics(void *context, sk_display_statistics *statistics) {
    if (!statistics) return;
    *statistics = (sk_display_statistics){0};
    if (!context || ![NSThread isMainThread]) return;
    *statistics = [(__bridge SKDisplay *)context view]->statistics;
}

void sk_display_clipboard_state(void *context, int32_t copy, int32_t paste, uint64_t generation) {
    SKDisplay *display = (__bridge SKDisplay *)context;
    if (display.clipboardGeneration != generation || (!copy && !paste)) display.clipboardAction = 0;
    display.clipboardGeneration = generation;
    display.clipboardCopyEnabled = copy != 0;
    display.clipboardPasteEnabled = paste != 0;
}
int32_t sk_display_clipboard_action(void *context) {
    SKDisplay *display = (__bridge SKDisplay *)context;
    int32_t action = display.clipboardAction;
    display.clipboardAction = 0;
    return action;
}
static NSPasteboard *clipboardBoard(const char *name) {
    return name ? [NSPasteboard pasteboardWithName:[NSString stringWithUTF8String:name]] : NSPasteboard.generalPasteboard;
}
int64_t sk_clipboard_revision(const char *name) {
    @autoreleasepool { return clipboardBoard(name).changeCount; }
}
int32_t sk_clipboard_read(const char *name, uint8_t *bytes, int32_t capacity) {
    @autoreleasepool {
        if (!bytes || capacity < 0) return -1;
        NSString *text = [clipboardBoard(name) stringForType:NSPasteboardTypeString];
        if (!text || text.length > (NSUInteger)capacity) return -1;
        NSData *encoded = [text dataUsingEncoding:NSUTF8StringEncoding allowLossyConversion:NO];
        if (!encoded || encoded.length > (NSUInteger)capacity) return -1;
        memcpy(bytes, encoded.bytes, encoded.length);
        return (int32_t)encoded.length;
    }
}
int32_t sk_clipboard_write(const char *name, const uint8_t *bytes, int32_t count, int64_t revision) {
    @autoreleasepool {
        if (!bytes || count < 0) return 0;
        NSPasteboard *board = clipboardBoard(name);
        if (board.changeCount != revision) return 0;
        NSString *text = [[NSString alloc] initWithBytes:bytes length:(NSUInteger)count encoding:NSUTF8StringEncoding];
        if (!text) return 0;
        [board clearContents];
        return [board setString:text forType:NSPasteboardTypeString] ? 1 : 0;
    }
}
