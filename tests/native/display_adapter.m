// Exercise real AppKit drawing/event dispatch. Device/VM behavior is covered by
// Yugolang and guest tests; this test uses only the narrow presentation ABI.
#import <AppKit/AppKit.h>
#import <QuartzCore/QuartzCore.h>
#import <Carbon/Carbon.h>
#import <IOKit/hidsystem/IOLLEvent.h>
#include "display.h"
#import "window_controls_objc.h"
#include "display_profile.h"
#include <assert.h>
#include <stdio.h>
static NSBitmapImageRep *capture(NSView *view) {
    // Hosted layers use layout, not drawRect. Capture the actual AppKit layer
    // hierarchy into an explicit sRGB bitmap; this is not a screen photograph.
    [view layoutSubtreeIfNeeded];
    NSBitmapImageRep *bitmap = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
    // Choose an explicit destination profile BEFORE drawing, instead of
    // interpreting the desktop's device RGB bytes as generic RGB afterward.
    bitmap = [bitmap bitmapImageRepByRetaggingWithColorSpace:NSColorSpace.sRGBColorSpace];
    [view cacheDisplayInRect:view.bounds toBitmapImageRep:bitmap];
    return bitmap;
}
static void no_animations(CALayer *layer) {
    assert(layer.animationKeys.count == 0);
    for (CALayer *child in layer.sublayers) no_animations(child);
}
static void color(NSBitmapImageRep *image, NSInteger x, NSInteger y, int r, int g, int b) {
    // The destination is explicitly sRGB. Compare its samples directly;
    // getColorAtX:y: creates a device NSColor and a further conversion would
    // reinterpret these bytes through the desktop profile a second time.
    NSUInteger components[4] = {0};
    [image getPixel:components atX:x y:y];
    if (components[0] != (NSUInteger)r || components[1] != (NSUInteger)g || components[2] != (NSUInteger)b) {
        fprintf(stderr, "pixel (%ld,%ld): %lu,%lu,%lu expected %d,%d,%d\n",
            (long)x, (long)y, (unsigned long)components[0], (unsigned long)components[1],
            (unsigned long)components[2], r, g, b);
    }
    assert(components[0] == (NSUInteger)r && components[1] == (NSUInteger)g && components[2] == (NSUInteger)b);
}
static NSEvent *key(NSWindow *window, NSEventType type, unsigned short code, NSEventModifierFlags flags, BOOL repeat) {
    return [NSEvent keyEventWithType:type location:NSZeroPoint modifierFlags:flags
        timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber context:nil characters:@"a"
        charactersIgnoringModifiers:@"a" isARepeat:repeat keyCode:code];
}
static sk_display_event next(void *context, uint32_t kind) {
    sk_display_event event = {0};
    assert(sk_display_next_input(context, &event) == 1 && event.kind == kind);
    return event;
}
static void no_input(void *context) {
    sk_display_event event = {0};
    assert(sk_display_next_input(context, &event) == 0);
}
static sk_display_timing timing(void *context) {
    sk_display_timing result = {0};
    sk_display_get_timing(context, &result);
    return result;
}
static sk_display_timing wait_refresh(void *context, uint64_t previous, const char *phase) {
    // Functional callback delivery check, not a refresh-rate benchmark. Allow
    // desktop scheduling slack; a lost callback source must still fail the test.
    const CFTimeInterval callbackTimeoutSeconds = 2;
    CFTimeInterval deadline = CACurrentMediaTime() + callbackTimeoutSeconds;
    while (CACurrentMediaTime() < deadline) {
        assert(sk_display_poll(context) == 0);
        sk_display_timing current = timing(context);
        if (current.mode == SK_DISPLAY_TIMING_REFRESH && current.has_tick && current.sequence != previous) return current;
        [NSThread sleepForTimeInterval:0.001]; // yield between nonblocking event pumps
    }
    sk_display_timing last = timing(context);
    fprintf(stderr, "refresh timeout (%s): mode=%u tick=%d sequence=%llu previous=%llu active=%d\n",
        phase, last.mode, last.has_tick, (unsigned long long)last.sequence,
        (unsigned long long)previous, NSApp.active);
    for (NSWindow *window in NSApp.windows)
        fprintf(stderr, "window visible=%d key=%d minimized=%d occlusion=%lu screen=%d\n",
            window.isVisible, window.isKeyWindow, window.isMiniaturized,
            (unsigned long)window.occlusionState, window.screen != nil);
    assert(!"native display link did not deliver a fresh token");
    return (sk_display_timing){0};
}
static void check_refresh(void *context, NSWindow *window) {
    if (@available(macOS 14.0, *)) {
        // An occluded view correctly suspends its display link. Establish the
        // visible-window precondition before testing callback delivery; input
        // acceptance later in this test already requires foreground activation.
        [NSApp activateIgnoringOtherApps:YES];
        [window makeKeyAndOrderFront:nil];
        sk_display_timing first = wait_refresh(context, timing(context).sequence, "initial");
        sk_display_timing repeated = timing(context);
        assert(repeated.has_tick && repeated.sequence == first.sequence); // queries never consume tokens
        assert(repeated.wait_ms >= 1 && repeated.wait_ms <= 10);
        // Simulate a screen notification without requiring a second physical
        // monitor. NSView owns retargeting; our boundary must discard stale hints.
        [window.delegate windowDidChangeScreen:[NSNotification notificationWithName:NSWindowDidChangeScreenNotification object:window]];
        assert(!timing(context).has_tick);
        first = wait_refresh(context, first.sequence, "screen change");
        [window orderOut:nil];
        assert(timing(context).mode == SK_DISPLAY_TIMING_SUSPENDED);
        [window makeKeyAndOrderFront:nil];
        first = wait_refresh(context, first.sequence, "show after hide");
        // Fault injection at the host boundary: pause just the native source.
        // The public application has no switch that can accidentally disable it.
        CADisplayLink *link = [(NSObject *)window.delegate valueForKey:@"refreshLink"];
        assert(link);
        link.paused = YES;
        [NSThread sleepForTimeInterval:0.3]; // Exceed the 250 ms watchdog.
        assert(timing(context).mode == SK_DISPLAY_TIMING_TIMER);
        // Also exercise an unavailable source (older OS or creation failure).
        // Retain the paused link locally so this test can restore the same owner.
        [(NSObject *)window.delegate setValue:nil forKey:@"refreshLink"];
        assert(timing(context).mode == SK_DISPLAY_TIMING_TIMER);
        [(NSObject *)window.delegate setValue:link forKey:@"refreshLink"];
        link.paused = NO;
        wait_refresh(context, first.sequence, "watchdog recovery");
    } else {
        assert(timing(context).mode == SK_DISPLAY_TIMING_TIMER);
    }
}
// A direct native-event fixture supplies fractional host deltas. It exercises
// the same NSView handlers as AppKit without a global event tap or HID injection.
@interface RelativeMotion : NSEvent
@property(nonatomic) CGFloat testX;
@property(nonatomic) CGFloat testY;
@property(nonatomic) NSTimeInterval testTime;
@end
@implementation RelativeMotion
- (CGFloat)deltaX { return self.testX; }
- (CGFloat)deltaY { return self.testY; }
- (NSTimeInterval)timestamp { return self.testTime; }
@end
static void host_motion(NSView *view, double x, double y, NSTimeInterval timestamp) {
    RelativeMotion *event = [RelativeMotion new];
    event.testX = x;
    event.testY = y;
    event.testTime = timestamp;
    [view mouseMoved:event];
}
static BOOL is_captured(NSWindow *window) {
    return [[(NSObject *)window.delegate valueForKey:@"captured"] boolValue];
}
static void capture_shortcut(NSWindow *window) {
    NSEventModifierFlags chord = NSEventModifierFlagControl | NSEventModifierFlagOption;
    [window.contentView keyDown:key(window, NSEventTypeKeyDown, kVK_ANSI_M, chord, NO)];
    [window.contentView keyUp:key(window, NSEventTypeKeyUp, kVK_ANSI_M, chord, NO)];
}
static void begin_capture(void *context, NSWindow *window) {
    capture_shortcut(window);
    if (!is_captured(window)) {
        // A busy desktop can change eligibility between synthetic gestures.
        // Preserve the failure and report its native preconditions.
        fprintf(stderr, "capture eligibility: active=%d key=%d visible=%d occluded=%d input=%d\n",
            NSApp.active, window.isKeyWindow, window.isVisible,
            !(window.occlusionState & NSWindowOcclusionStateVisible),
            [[(NSObject *)window.delegate valueForKey:@"inputEnabled"] boolValue]);
    }
    assert(is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE);
    no_input(context);
}
static void check_relative_input(void *context, NSWindow *window) {
    // Only a foreground, key, visible window may disassociate the host cursor.
    [NSApp activateIgnoringOtherApps:YES];
    [window makeKeyAndOrderFront:nil];
    CFTimeInterval deadline = CACurrentMediaTime() + 2; // desktop activation slack
    while ((!NSApp.active || !window.isKeyWindow) && CACurrentMediaTime() < deadline) {
        sk_display_poll(context);
        [NSThread sleepForTimeInterval:0.001];
    }
    assert(NSApp.active && window.isKeyWindow);
    sk_display_input_state(context, 1, 1, 10); // relative, enabled, input-generation token
    NSView *view = window.contentView;
    host_motion(view, 50, 50, NSProcessInfo.processInfo.systemUptime);
    no_input(context); // released pointer cannot move the guest
    begin_capture(context, window);
    host_motion(view, .6, -.6, NSProcessInfo.processInfo.systemUptime);
    no_input(context);
    host_motion(view, .6, -.6, NSProcessInfo.processInfo.systemUptime);
    sk_display_event motion = next(context, SK_DISPLAY_INPUT_RELATIVE);
    assert(motion.x == 1 && motion.y == -1);
    // No fit/Retina scaling, and deltas are not clamped to absolute-axis bounds.
    host_motion(view, -40000, 50000, NSProcessInfo.processInfo.systemUptime);
    motion = next(context, SK_DISPLAY_INPUT_RELATIVE);
    assert(motion.x == -39999 && motion.y == 49999); // retained +/- .2 fractions
    host_motion(view, 99, 99, 0); // native event predates capture
    no_input(context);
    // Repeated shortcut downs must not oscillate capture or reach the guest.
    NSEventModifierFlags chord = NSEventModifierFlagControl | NSEventModifierFlagOption;
    [view keyDown:key(window, NSEventTypeKeyDown, kVK_ANSI_M, chord, YES)];
    assert(is_captured(window));
    [view keyUp:key(window, NSEventTypeKeyUp, kVK_ANSI_M, chord, NO)];
    no_input(context);
    capture_shortcut(window);
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE);
    no_input(context);
    begin_capture(context, window);
    [window.delegate windowDidResignKey:[NSNotification notificationWithName:NSWindowDidResignKeyNotification object:window]];
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE);
    begin_capture(context, window);
    sk_display_input_state(context, 1, 0, 11); // pause releases before worker quiescence
    assert(!is_captured(window));
    capture_shortcut(window);
    assert(!is_captured(window));
    no_input(context);
    sk_display_input_state(context, 1, 1, 12); // resume never automatically captures
    assert(!is_captured(window));
    begin_capture(context, window);
    sk_display_input_state(context, 1, 1, 13); // reset while input remains eligible
    assert(!is_captured(window));
    no_input(context);
    begin_capture(context, window);
    for (unsigned i = 0; i <= SK_DISPLAY_INPUT_CAPACITY; ++i)
        host_motion(view, 2, 3, NSProcessInfo.processInfo.systemUptime);
    assert(!is_captured(window)); // overflow also releases host routing
    next(context, SK_DISPLAY_INPUT_RELEASE);
    no_input(context);
    begin_capture(context, window);
    sk_display_discard_input(context); // shutdown/error ownership barrier
    sk_display_discard_input(context); // idempotent, no extra cursor unhide
    assert(!is_captured(window));
    sk_display_input_state(context, 0, 1, 14); // remaining absolute drawing checks
}
static void check_absolute_capture(void *context, NSWindow *window) {
    NSView *view = window.contentView;
    sk_display_input_state(context, 0, 1, 30);
    sk_display_discard_input(context);
    // The 2x2 scanout fits a 300x300 square centered in the 600x300 view.
    // Seed a quarter-image position, including the horizontal letterbox offset.
    NSEvent *quarter = [NSEvent mouseEventWithType:NSEventTypeMouseMoved
        location:NSMakePoint(225, 225) modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime
        windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:0 pressure:0];
    [view mouseMoved:quarter];
    sk_display_event position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 8192 && position.y == 8192);
    begin_capture(context, window);
    assert([window.title containsString:@"Control-Option-M"]);
    host_motion(view, 75, 75, NSProcessInfo.processInfo.systemUptime);
    position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 16384 && position.y == 16384); // one quarter of the FITTED image
    // The hidden cursor stays at its anchor. Captured clicks use the accumulated
    // guest position even if their native location is outside the fitted image.
    NSEvent *button = [NSEvent mouseEventWithType:NSEventTypeLeftMouseDown location:NSZeroPoint
        modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime
        windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:1 pressure:1];
    [view mouseDown:button];
    position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 16384 && position.y == 16384);
    assert(next(context, SK_DISPLAY_INPUT_BUTTON).value == 1);
    host_motion(view, 1e9, -1e9, NSProcessInfo.processInfo.systemUptime);
    position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 32767 && position.y == 0);
    host_motion(view, -75, 75, NSProcessInfo.processInfo.systemUptime);
    position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 24575 && position.y == 8192); // edge excess was discarded
    host_motion(view, NAN, 10, NSProcessInfo.processInfo.systemUptime);
    host_motion(view, 10, INFINITY, NSProcessInfo.processInfo.systemUptime);
    host_motion(view, 10, 10, 0); // cannot replay a pre-capture native event
    no_input(context);
    // The reserved chord's repeats and key-up must never become guest M keys.
    NSEventModifierFlags chord = NSEventModifierFlagControl | NSEventModifierFlagOption;
    [view keyDown:key(window, NSEventTypeKeyDown, kVK_ANSI_M, chord, YES)];
    [view keyUp:key(window, NSEventTypeKeyUp, kVK_ANSI_M, chord, NO)];
    assert(is_captured(window));
    no_input(context);
    capture_shortcut(window);
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE); // releases the held button too
    host_motion(view, 10, 10, 0); // stale events stay rejected AFTER release
    no_input(context);
    // Menu and shortcut share one operation, including dynamic availability.
    NSMenu *menu = [NSApp.mainMenu itemWithTitle:@"View"].submenu;
    [menu update];
    NSMenuItem *captureItem = [menu itemWithTitle:@"Capture Mouse"];
    assert(captureItem && captureItem.enabled);
    assert([captureItem.keyEquivalent isEqualToString:@"m"]);
    assert(captureItem.keyEquivalentModifierMask == chord);
    assert([NSApp sendAction:captureItem.action to:captureItem.target from:captureItem]);
    assert(is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE);
    [menu update];
    assert([captureItem.title isEqualToString:@"Release Mouse"]);
    sk_display_input_state(context, 0, 0, 31); // pause releases absolute capture too
    assert(!is_captured(window));
    [menu update];
    assert(!captureItem.enabled);
    capture_shortcut(window);
    assert(!is_captured(window));
    no_input(context);
    sk_display_input_state(context, 0, 1, 32);
    assert(!is_captured(window)); // resume never recaptures
    begin_capture(context, window);
    sk_display_input_state(context, 0, 1, 33); // reset/generation barrier
    assert(!is_captured(window));
    no_input(context);
    begin_capture(context, window);
    [window.delegate windowDidResignKey:[NSNotification notificationWithName:NSWindowDidResignKeyNotification object:window]];
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE);
    begin_capture(context, window);
    for (unsigned i = 0; i <= SK_DISPLAY_INPUT_CAPACITY; ++i)
        host_motion(view, i % 2 ? -1 : 1, 0, NSProcessInfo.processInfo.systemUptime);
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE); // bounded queue overflow restores the host
    no_input(context);
    begin_capture(context, window);
    [window setContentSize:NSMakeSize(600, 400)];
    assert(!is_captured(window)); // geometry changes cannot strand the hidden anchor
    next(context, SK_DISPLAY_INPUT_RELEASE);
    [window setContentSize:NSMakeSize(600, 300)];
    begin_capture(context, window);
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    assert(!is_captured(window));
    next(context, SK_DISPLAY_INPUT_RELEASE); // scanout loss
    uint8_t pixels[2 * 2 * 4] = {0};
    assert(sk_display_present(context, pixels, 2, 2) == 0);
    // Clearing the scanout discards the old position. The first capture without
    // an intervening absolute event starts at the center, retaining fractions.
    begin_capture(context, window);
    for (unsigned i = 0; i < 10; ++i)
        host_motion(view, 0.001, 0, NSProcessInfo.processInfo.systemUptime);
    position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 16385 && position.y == 16384);
    no_input(context);
    sk_display_discard_input(context); // teardown is idempotent in either mode
    sk_display_discard_input(context);
    assert(!is_captured(window));
    assert(![[(NSObject *)window.delegate valueForKey:@"mouseDisconnected"] boolValue]);
    [NSThread sleepForTimeInterval:0.2]; // drain only the explicit resize request
    int32_t width = 0, height = 0;
    assert(sk_display_next_size(context, &width, &height) == 1);
    assert(width == 600 && height == 300);
}
static void check_input(void *context, NSWindow *window) {
    NSView *view = window.contentView;
    sk_display_discard_input(context);
    // M alone still reaches the guest, as does the former Control-Option-G
    // shortcut. Only the requested Control-Option-M combination is host-owned.
    for (NSNumber *code in @[@(kVK_ANSI_M), @(kVK_ANSI_G)]) {
        NSEventModifierFlags modifiers = code.unsignedShortValue == kVK_ANSI_G
            ? NSEventModifierFlagControl | NSEventModifierFlagOption : 0;
        [view keyDown:key(window, NSEventTypeKeyDown, code.unsignedShortValue, modifiers, NO)];
        sk_display_event letter = next(context, SK_DISPLAY_INPUT_KEY);
        assert(letter.code == code.unsignedShortValue && letter.value == 1);
        [view keyUp:key(window, NSEventTypeKeyUp, code.unsignedShortValue, modifiers, NO)];
        assert(next(context, SK_DISPLAY_INPUT_KEY).value == 0);
    }
    // Host Quit follows the host layout, even if logical Q is on another
    // physical key. Guest input still uses physical keycode positions.
    NSEvent *quit = [NSEvent keyEventWithType:NSEventTypeKeyDown location:NSZeroPoint
        modifierFlags:NSEventModifierFlagCommand timestamp:0 windowNumber:window.windowNumber
        context:nil characters:@"q" charactersIgnoringModifiers:@"q" isARepeat:NO keyCode:kVK_ANSI_A];
    assert(![view performKeyEquivalent:quit]);
    no_input(context);
    [window sendEvent:key(window, NSEventTypeKeyDown, kVK_ANSI_A, 0, NO)];
    sk_display_event event = next(context, SK_DISPLAY_INPUT_KEY);
    assert(event.code == kVK_ANSI_A && event.value == 1);
    [window sendEvent:key(window, NSEventTypeKeyDown, kVK_ANSI_A, 0, YES)];
    no_input(context); // the guest owns repeat timing
    [window sendEvent:key(window, NSEventTypeKeyUp, kVK_ANSI_A, 0, NO)];
    assert(next(context, SK_DISPLAY_INPUT_KEY).value == 0);
    // Both shifts held, then left released while aggregate Shift stays set.
    [view flagsChanged:key(window, NSEventTypeFlagsChanged, kVK_Shift,
        NSEventModifierFlagShift | NX_DEVICELSHIFTKEYMASK | NX_DEVICERSHIFTKEYMASK, NO)];
    assert(next(context, SK_DISPLAY_INPUT_KEY).value == 1);
    [view flagsChanged:key(window, NSEventTypeFlagsChanged, kVK_Shift,
        NSEventModifierFlagShift | NX_DEVICERSHIFTKEYMASK, NO)];
    assert(next(context, SK_DISPLAY_INPUT_KEY).value == 0);
    [view flagsChanged:key(window, NSEventTypeFlagsChanged, kVK_CapsLock, NSEventModifierFlagCapsLock, NO)];
    assert(next(context, SK_DISPLAY_INPUT_KEY).value == 1);
    assert(next(context, SK_DISPLAY_INPUT_KEY).value == 0);
    NSEvent *center = [NSEvent mouseEventWithType:NSEventTypeLeftMouseDown location:NSMakePoint(300, 150)
        modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:1 pressure:1];
    [view mouseDown:center];
    event = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(event.x == 16384 && event.y == 16384); // center of letterboxed 300-point square
    event = next(context, SK_DISPLAY_INPUT_BUTTON);
    assert(event.code == 0 && event.value == 1);
    NSEvent *outside = [NSEvent mouseEventWithType:NSEventTypeLeftMouseUp location:NSMakePoint(600, -10)
        modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:1 pressure:0];
    [view mouseUp:outside];
    event = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(event.x == SK_DISPLAY_COORDINATE_MAX && event.y == SK_DISPLAY_COORDINATE_MAX);
    assert(next(context, SK_DISPLAY_INPUT_BUTTON).value == 0); // release even beyond image bounds
    [view mouseDown:outside];
    no_input(context); // letterbox cannot press a guest button
    [view keyDown:key(window, NSEventTypeKeyDown, kVK_ANSI_A, 0, NO)];
    [window.delegate windowDidResignKey:[NSNotification notificationWithName:NSWindowDidResignKeyNotification object:window]];
    next(context, SK_DISPLAY_INPUT_RELEASE); // pending key event was discarded on focus loss
    no_input(context);
    for (unsigned i = 0; i < SK_DISPLAY_INPUT_CAPACITY + 1; ++i) [view keyDown:key(window, NSEventTypeKeyDown, kVK_ANSI_A, 0, NO)];
    next(context, SK_DISPLAY_INPUT_RELEASE);
    no_input(context);
}
static void check_tiles_and_cursor(void *context, NSWindow *window) {
    // Two 2x2 tiles form a 4x2 surface. The existing 600x300 view is an exact
    // aspect match, with each guest pixel spanning 150 logical points.
    uint8_t red[] = {0,0,255,0, 0,0,255,0, 0,0,255,0, 0,0,255,0};
    uint8_t green[] = {0,255,0,0, 0,255,0,0, 0,255,0,0, 0,255,0,0};
    assert(sk_display_begin(context, 4, 2, 2) == 0);
    assert(sk_display_tile(context, 0, red, 2, 2) == 0);
    assert(sk_display_tile(context, 1, green, 2, 2) == 0);
    memset(red, 0, sizeof(red)); // each tile takes an owned copy
    assert(sk_display_tile(context, 2, green, 2, 2) != 0);
    assert(sk_display_tile(context, 0, green, 1, 2) != 0);
    NSBitmapImageRep *image = capture(window.contentView);
    color(image, image.pixelsWide / 4, image.pixelsHigh / 4, 255, 0, 0);
    color(image, 3 * image.pixelsWide / 4, image.pixelsHigh / 4, 0, 255, 0);
    // Half-alpha blue followed by transparent padding, in straight BGRA bytes.
    uint8_t cursor[] = {255,0,0,128, 0,0,0,0, 0,0,0,0, 0,0,0,0};
    assert(sk_display_cursor(context, cursor, 2, 2) == 0);
    sk_display_move_cursor(context, 1, 0);
    image = capture(window.contentView);
    color(image, 3 * image.pixelsWide / 8, image.pixelsHigh / 4, 127, 0, 128);
    color(image, 5 * image.pixelsWide / 8, image.pixelsHigh / 4, 0, 255, 0); // transparent padding
    sk_display_move_cursor(context, 3, 1); // clips right/bottom and restores old pixels
    image = capture(window.contentView);
    color(image, 3 * image.pixelsWide / 8, image.pixelsHigh / 4, 255, 0, 0);
    color(image, 7 * image.pixelsWide / 8, 3 * image.pixelsHigh / 4, 0, 127, 128);
    assert(sk_display_cursor(context, NULL, 0, 0) == 0);
    // Updating one tile preserves the other tile and cannot revive a hidden cursor.
    assert(sk_display_tile(context, 0, green, 2, 2) == 0);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 4, image.pixelsHigh / 4, 0, 255, 0);
    color(image, 7 * image.pixelsWide / 8, 3 * image.pixelsHigh / 4, 0, 255, 0);
    // Two uploads before the next pump coalesce to one layer update. The other
    // tile keeps its native image; a hidden cursor must not be revived.
    CALayer *canvas = window.contentView.layer.sublayers.firstObject;
    id unchanged = canvas.sublayers[1].contents;
    sk_display_profile(context, 1);
    assert(sk_display_tile(context, 0, green, 2, 2) == 0);
    assert(sk_display_tile(context, 0, green, 2, 2) == 0);
    [window.contentView layoutSubtreeIfNeeded];
    sk_display_statistics statistics = {0};
    sk_display_get_statistics(context, &statistics);
    assert(statistics.images == 2 && statistics.layer_updates == 1 && statistics.tile_updates == 1);
    assert(canvas.sublayers[1].contents == unchanged);
    assert(statistics.draws == 0 && statistics.draw_ns == 0); // no NSView raster pass
    no_animations(window.contentView.layer);
    assert(statistics.image_ns > 0 && statistics.layer_ns > 0);
    // A poll can dispatch no events and still run AppKit/transaction work.
    // Check accounting relationships, not a machine-dependent timing threshold.
    assert(sk_display_poll(context) == 0);
    assert(sk_display_poll(context) == 0);
    sk_display_get_statistics(context, &statistics);
    assert(statistics.polls == 2);
    assert(statistics.poll_ns >= statistics.dispatch_ns + statistics.update_ns);
    assert(statistics.max_poll_ns <= statistics.poll_ns);
    sk_display_poll_sample sample = {0};
    sk_display_get_last_poll(context, &sample);
    assert(sample.sequence == 2 && sample.started_ns > 0);
    assert(sample.total_ns <= statistics.max_poll_ns);
    assert(sample.layout_ns + sample.retrieve_ns + sample.send_ns + sample.update_ns +
        sample.cleanup_ns <= sample.total_ns);
    assert(sample.events <= statistics.events);
    sk_display_profile(context, 0);
    assert(sk_display_tile(context, 0, green, 2, 2) == 0);
    [window.contentView layoutSubtreeIfNeeded];
    assert(sk_display_poll(context) == 0);
    sk_display_statistics stopped = {0};
    sk_display_get_statistics(context, &stopped);
    assert(stopped.images == statistics.images && stopped.draw_ns == statistics.draw_ns);
    assert(stopped.polls == statistics.polls && stopped.poll_ns == statistics.poll_ns);
    assert(stopped.dispatch_ns == statistics.dispatch_ns && stopped.update_ns == statistics.update_ns);
    assert(stopped.events == statistics.events && stopped.max_poll_ns == statistics.max_poll_ns);
    assert(stopped.layer_ns == statistics.layer_ns && stopped.layer_updates == statistics.layer_updates);
    assert(stopped.tile_updates == statistics.tile_updates && stopped.cursor_updates == statistics.cursor_updates);
    sk_display_poll_sample frozen = {0};
    sk_display_get_last_poll(context, &frozen);
    assert(memcmp(&sample, &frozen, sizeof(sample)) == 0);
    sk_display_profile(context, 1);
    sk_display_get_statistics(context, &stopped);
    assert(stopped.images == 0 && stopped.draws == 0 && stopped.polls == 0);
    assert(stopped.poll_ns == 0 && stopped.dispatch_ns == 0 && stopped.update_ns == 0);
    assert(stopped.events == 0 && stopped.max_poll_ns == 0);
    assert(stopped.layer_ns == 0 && stopped.layer_updates == 0);
    assert(stopped.tile_updates == 0 && stopped.cursor_updates == 0);
    sk_display_get_last_poll(context, &sample);
    sk_display_poll_sample empty = {0};
    assert(memcmp(&sample, &empty, sizeof(sample)) == 0);
    sk_display_profile(context, 0);
    // A hotspot can place the cursor origin outside the top-left corner. Its
    // remaining pixel is visible, but it must not paint the letterbox above it.
    [window setContentSize:NSMakeSize(600, 400)];
    uint8_t blue[] = {255,0,0,255, 255,0,0,255, 255,0,0,255, 255,0,0,255};
    assert(sk_display_cursor(context, blue, 2, 2) == 0);
    sk_display_move_cursor(context, -1, -1);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 8, image.pixelsHigh / 16, 0, 0, 0);
    color(image, image.pixelsWide / 8, 5 * image.pixelsHigh / 16, 0, 0, 255);
    color(image, 3 * image.pixelsWide / 8, 5 * image.pixelsHigh / 16, 0, 255, 0);
    // Moving an existing cursor changes geometry only: no copied images, base
    // tile changes or implicit position animation, even across the image edge.
    sk_display_profile(context, 1);
    sk_display_move_cursor(context, 3, 1);
    [window.contentView layoutSubtreeIfNeeded];
    sk_display_get_statistics(context, &statistics);
    assert(statistics.images == 0 && statistics.tile_updates == 0);
    assert(statistics.layer_updates == 1 && statistics.cursor_updates == 1);
    no_animations(window.contentView.layer);
    sk_display_profile(context, 0);
    assert(sk_display_cursor(context, NULL, 0, 0) == 0);
    // Fractional host scaling must not introduce cracks at tile boundaries.
    [window setContentSize:NSMakeSize(601, 301)];
    assert(sk_display_begin(context, 5, 3, 2) == 0);
    for (int index = 0; index < 6; ++index) {
        int width = index % 3 == 2 ? 1 : 2;
        int height = index >= 3 ? 1 : 2;
        assert(sk_display_tile(context, index, green, width, height) == 0);
    }
    image = capture(window.contentView);
    // Stay well inside the fitted image's outer edges while crossing every
    // interior tile boundary, in both axes and at the tiles' junctions.
    for (NSInteger y = image.pixelsHigh / 6; y < 5 * image.pixelsHigh / 6; ++y) {
        for (NSInteger x = image.pixelsWide / 6; x < 5 * image.pixelsWide / 6; ++x) {
            color(image, x, y, 0, 255, 0);
        }
    }
    // Distinct rows, including a one-pixel bottom edge tile, catch a second
    // coordinate flip in the child hierarchy that a solid-color seam test misses.
    assert(sk_display_begin(context, 2, 3, 2) == 0);
    uint8_t top[] = {0,0,255,0, 0,0,255,0, 0,0,255,0, 0,0,255,0};
    assert(sk_display_tile(context, 0, top, 2, 2) == 0);
    assert(sk_display_tile(context, 1, green, 2, 1) == 0);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 2, image.pixelsHigh / 3, 255, 0, 0);
    color(image, image.pixelsWide / 2, 5 * image.pixelsHigh / 6, 0, 255, 0);
    // A backing-scale notification updates hosted geometry without reuploading
    // pixels. Moving between actual physical displays remains a manual check.
    sk_display_profile(context, 1);
    [window.contentView viewDidChangeBackingProperties];
    [window.contentView layoutSubtreeIfNeeded];
    sk_display_get_statistics(context, &statistics);
    assert(statistics.images == 0 && statistics.layer_updates == 1 && statistics.tile_updates == 2);
    for (CALayer *layer in window.contentView.layer.sublayers.firstObject.sublayers) {
        assert(layer.contentsScale == window.backingScaleFactor);
    }
    no_animations(window.contentView.layer);
    sk_display_profile(context, 0);
}
static void check_layer_reuse(void *context, NSWindow *window) {
    CALayer *canvas = window.contentView.layer.sublayers.firstObject;
    // The prior fixture ends with two tiles and a hidden cursor. Replace a
    // vertical surface with a horizontal one using the same two native slots.
    CALayer *first = canvas.sublayers[0];
    CALayer *second = canvas.sublayers[1];
    assert(canvas.sublayers.count == 3);
    assert(sk_display_begin(context, 4, 2, 2) == 0);
    NSBitmapImageRep *image = capture(window.contentView);
    assert(canvas.sublayers[0] == first && canvas.sublayers[1] == second);
    assert(!first.contents && !second.contents); // no stale image after replacement
    color(image, image.pixelsWide / 4, image.pixelsHigh / 2, 0, 0, 0);
    color(image, 3 * image.pixelsWide / 4, image.pixelsHigh / 2, 0, 0, 0);
    uint8_t red[] = {0,0,255,0, 0,0,255,0, 0,0,255,0, 0,0,255,0};
    assert(sk_display_tile(context, 0, red, 2, 2) == 0);
    image = capture(window.contentView);
    color(image, image.pixelsWide / 4, image.pixelsHigh / 2, 255, 0, 0);
    color(image, 3 * image.pixelsWide / 4, image.pixelsHigh / 2, 0, 0, 0);
    // Shrink removes the excess slot; grow preserves the surviving slot and
    // creates empty new ones below the cursor. Neither operation revives pixels.
    sk_display_profile(context, 1);
    assert(sk_display_begin(context, 2, 2, 2) == 0);
    assert(sk_display_poll(context) == 0);
    sk_display_poll_sample sample = {0};
    sk_display_get_last_poll(context, &sample);
    assert(sample.sequence == 1 && sample.layer_updates == 1 && sample.tile_updates == 1);
    sk_display_profile(context, 0);
    assert(canvas.sublayers.count == 2 && canvas.sublayers[0] == first);
    assert(!second.superlayer && !first.contents);
    assert(sk_display_begin(context, 6, 2, 2) == 0);
    image = capture(window.contentView);
    assert(canvas.sublayers.count == 4 && canvas.sublayers[0] == first);
    for (CALayer *layer in canvas.sublayers) assert(!layer.contents);
    color(image, image.pixelsWide / 2, image.pixelsHigh / 2, 0, 0, 0);
    no_animations(window.contentView.layer);
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    [window.contentView layoutSubtreeIfNeeded];
    assert(canvas.sublayers.count == 1 && !canvas.sublayers[0].contents);
    assert(!first.superlayer); // clear releases every tile slot, not just images
}
static NSWindow *guest_window(void) {
    // Key status depends on desktop focus policy, not window ownership.
    for (NSWindow *window in NSApp.windows)
        if ([window.title isEqualToString:@"Skopjemu — Guest display"] && window.isVisible) return window;
    return nil;
}
static void check_native_pixel_geometry(void *context, NSWindow *window, NSSize guestPixels) {
    assert(sk_display_poll(context) == 0);
    NSView *view = window.contentView;
    NSSize contentPixels = [view convertRectToBacking:view.bounds].size;
    // AppKit's whole-point frame constraint may add less than one logical
    // point of black padding. Even guest extents must fit exactly on Retina.
    CGFloat backingScale = window.backingScaleFactor;
    assert(contentPixels.width >= guestPixels.width && contentPixels.width < guestPixels.width + backingScale);
    assert(contentPixels.height >= guestPixels.height && contentPixels.height < guestPixels.height + backingScale);
    if (fmod(guestPixels.width, backingScale) == 0) assert(contentPixels.width == guestPixels.width);
    if (fmod(guestPixels.height, backingScale) == 0) assert(contentPixels.height == guestPixels.height);
    assert(NSEqualSizes(window.contentMinSize, view.bounds.size));
    assert(NSEqualSizes(window.contentMaxSize, view.bounds.size));
    [view layoutSubtreeIfNeeded];
    // The image must retain its exact pixel extent even when AppKit adds an
    // outer padding pixel. No transform may stretch it to the rounded window.
    CALayer *scanout = view.layer.sublayers[0];
    NSRect imagePixels = [view convertRectToBacking:NSRectFromCGRect(scanout.frame)];
    assert(NSEqualSizes(imagePixels.size, guestPixels));
    assert(NSEqualPoints(NSRectFromCGRect(scanout.frame).origin, NSZeroPoint));
}
static void check_native_pixel_pointer(void *context, NSWindow *window, NSInteger width, NSInteger height) {
    NSView *view = window.contentView;
    sk_display_discard_input(context);
    // Independent 0–32767 HID axis expectations at the corners and center of a
    // large source raster. Convert only the synthetic event into AppKit points;
    // do not use the presenter's image rectangle or input conversion helpers.
    const NSInteger coordinates[][2] = {{0, 0}, {width / 4, height / 4},
        {width / 2, height / 2}, {width - 1, height - 1}};
    const int32_t expected[][2] = {{0, 0}, {8192, 8192}, {16384, 16384},
        {(int32_t)lround((width - 1) * 32767.0 / width),
         (int32_t)lround((height - 1) * 32767.0 / height)}};
    for (NSUInteger index = 0; index < sizeof(coordinates) / sizeof(coordinates[0]); ++index) {
        CGFloat backingScale = window.backingScaleFactor;
        NSPoint point = NSMakePoint(coordinates[index][0] / backingScale,
                                   coordinates[index][1] / backingScale);
        NSEvent *motion = [NSEvent mouseEventWithType:NSEventTypeMouseMoved
            location:[view convertPoint:point toView:nil] modifierFlags:0
            timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:window.windowNumber
            context:nil eventNumber:0 clickCount:0 pressure:0];
        [view mouseMoved:motion];
        sk_display_event event = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
        assert(event.x == expected[index][0] && event.y == expected[index][1]);
    }
    no_input(context);
}
static void check_pinned_window(void) {
    assert(!sk_display_open(-1)); // unknown ABI policy must not silently enable scaling
    void *context = sk_display_open(SK_DISPLAY_SCALING_NONE);
    NSWindow *window = guest_window();
    assert(context && window);
    assert(!(window.styleMask & NSWindowStyleMaskResizable));
    assert(![window standardWindowButton:NSWindowZoomButton].enabled);
    assert(window.collectionBehavior & NSWindowCollectionBehaviorFullScreenNone);
    // A fit-mode saved frame exists from the preceding test. It must not win
    // over the guest's dimensions, including on a Retina host.
    assert(sk_display_begin(context, 1920, 1080, 128) == 0);
    check_native_pixel_geometry(context, window, NSMakeSize(1920, 1080));
    NSRect pinned = window.frame;
    NSMenu *menu = [NSApp.mainMenu itemWithTitle:@"View"].submenu;
    [menu update];
    for (NSString *title in @[@"Fit Window to Guest", @"Zoom Window", @"Enter Full Screen"]) {
        NSMenuItem *item = [menu itemWithTitle:title];
        assert(item && !item.enabled);
        // Disabled actions also reject direct invocation.
        assert([NSApp sendAction:item.action to:item.target from:item]);
        assert(NSEqualRects(window.frame, pinned));
    }
    // Programmatic resizes and screen constraints must not introduce scale.
    [window setContentSize:NSMakeSize(900, 600)];
    check_native_pixel_geometry(context, window, NSMakeSize(1920, 1080));
    NSRect oversized = window.screen.frame;
    oversized.size.width += 100; // deliberately extend beyond both screen edges
    oversized.size.height += 100;
    assert(NSEqualSizes([window constrainFrameRect:oversized toScreen:window.screen].size, oversized.size));
    // Odd image dimensions retain half-point extents at a 2x backing scale.
    assert(sk_display_begin(context, 641, 481, 128) == 0);
    check_native_pixel_geometry(context, window, NSMakeSize(641, 481));
    [window.contentView viewDidChangeBackingProperties];
    check_native_pixel_geometry(context, window, NSMakeSize(641, 481));

    // Higher guest resolutions enlarge the native-pixel window. The bound is
    // independent of firmware mode choices; invalid begin retains the surface.
    NSRect visible = window.screen.visibleFrame;
    [window setFrameTopLeftPoint:NSMakePoint(NSMaxX(visible) - window.frame.size.width, NSMaxY(visible))];
    assert(sk_display_begin(context, 2560, 1440, 128) == 0);
    check_native_pixel_geometry(context, window, NSMakeSize(2560, 1440));
    check_native_pixel_pointer(context, window, 2560, 1440);
    assert(sk_display_begin(context, 2880, 1800, 128) == 0);
    check_native_pixel_geometry(context, window, NSMakeSize(2880, 1800));
    check_native_pixel_pointer(context, window, 2880, 1800);
    if (window.frame.size.width <= visible.size.width && window.frame.size.height <= visible.size.height)
        assert(NSContainsRect(visible, window.frame)); // modeset translates the frame into view, without scaling
    // Independently expected 23x15 tile grid: its final tile is 64x8 pixels.
    // Capture that distant edge to detect truncation or an undersized backing.
    uint8_t edgePixels[64 * 8 * 4] = {0};
    for (size_t offset = 0; offset < sizeof(edgePixels); offset += 4) edgePixels[offset + 2] = 255;
    assert(sk_display_tile(context, 344, edgePixels, 64, 8) == 0);
    uint8_t firstPixels[128 * 128 * 4] = {0};
    for (size_t offset = 0; offset < sizeof(firstPixels); offset += 4) firstPixels[offset + 1] = 255;
    assert(sk_display_tile(context, 0, firstPixels, 128, 128) == 0);
    NSBitmapImageRep *largeImage = capture(window.contentView);
    assert(largeImage.pixelsWide == 2880 && largeImage.pixelsHigh == 1800);
    // Both vertical extremes must display source pixels. The host must not
    // insert bars when the guest raster already fills the pinned window.
    color(largeImage, 0, 0, 0, 255, 0);
    color(largeImage, 127, 127, 0, 255, 0);
    color(largeImage, 2816, 1792, 255, 0, 0);
    color(largeImage, 2879, 1799, 255, 0, 0);
    color(largeImage, 2815, 1792, 0, 0, 0);
    assert(sk_display_begin(context, 3073, 1800, 128) == -1);
    assert(sk_display_begin(context, 2880, 3073, 128) == -1);
    check_native_pixel_geometry(context, window, NSMakeSize(2880, 1800));

    // One-pixel checkerboard lines expose any repeated/skipped/filtered source
    // pixels. Capture the real native view; do not calculate expected colors
    // using the presenter's scaling helpers.
    const int width = 640, height = 480;
    NSMutableData *pixels = [NSMutableData dataWithLength:width * height * 4];
    uint8_t *bytes = pixels.mutableBytes;
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            uint8_t value = ((x + y) % 2) ? 255 : 0;
            for (int channel = 0; channel < 3; ++channel) bytes[(y * width + x) * 4 + channel] = value;
        }
    }
    assert(sk_display_present(context, bytes, width, height) == 0);
    check_native_pixel_geometry(context, window, NSMakeSize(width, height));
    NSBitmapImageRep *image = capture(window.contentView);
    assert(image.pixelsWide == width && image.pixelsHigh == height);
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            int value = ((x + y) % 2) ? 255 : 0;
            color(image, x, y, value, value, value);
        }
    }
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    assert(NSEqualSizes([window.contentView convertRectToBacking:window.contentView.bounds].size,
                        NSMakeSize(width, height))); // clear keeps the previous pinned size
    [NSThread sleepForTimeInterval:0.2]; // pass fit mode's debounce deadline
    int32_t requestedWidth = 0, requestedHeight = 0;
    assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 0);
    sk_display_close(context);
}
static void check_window_preferences(void) {
    @autoreleasepool {
        void *context = sk_display_open(SK_DISPLAY_SCALING_FIT);
        NSWindow *window = guest_window();
        assert(context && window);
        assert(NSContainsRect(window.screen.visibleFrame, window.frame));
        NSSize initial = window.contentView.bounds.size;
        // Opt-in fit mode uses a desktop size in logical points, reduced only
        // to fit a small host screen. It must not double on a Retina display.
        assert(initial.width <= 1440 && initial.height <= 900);
        if (window.screen.visibleFrame.size.width >= 1500 &&
            window.screen.visibleFrame.size.height >= 1000) {
            assert(initial.width == 1440 && initial.height == 900);
        }
        [window setContentSize:NSMakeSize(960, 640)];
        assert(sk_display_poll(context) == 0);
        sk_display_close(context);
    }
    @autoreleasepool {
        void *context = sk_display_open(SK_DISPLAY_SCALING_FIT);
        NSWindow *window = guest_window();
        assert(context && window);
        assert(NSEqualSizes(window.contentView.bounds.size, NSMakeSize(960, 640)));
        int32_t width = 0, height = 0;
        assert(sk_display_next_size(context, &width, &height) == 0); // restoration is host-only
        sk_display_close(context);
    }
}
static void check_window_controls(void *context, NSWindow *window) {
    NSMenu *menu = [NSApp.mainMenu itemWithTitle:@"View"].submenu;
    NSMenuItem *fit = [menu itemWithTitle:@"Fit Window to Guest"];
    NSMenuItem *zoom = [menu itemWithTitle:@"Zoom Window"];
    NSMenuItem *fullScreen = [menu itemWithTitle:@"Enter Full Screen"];
    assert(fit && zoom && fullScreen);
    [menu update];
    assert(!fit.enabled); // no scanout yet
    assert(zoom.enabled && fullScreen.enabled);
    assert(fit.keyEquivalent.length == 0 && zoom.keyEquivalent.length == 0 &&
           fullScreen.keyEquivalent.length == 0); // guest Command shortcuts remain intact
    // Geometry alone suffices: there is no need to allocate/upload an entire
    // 1080p image to check fitting and the resulting absolute input coordinates.
    assert(sk_display_begin(context, 1920, 1080, 128) == 0);
    [menu update];
    assert(fit.enabled);
    assert([NSApp sendAction:fit.action to:fit.target from:fit]);
    NSSize fitted = window.contentView.bounds.size;
    assert(NSContainsRect(window.screen.visibleFrame, window.frame));
    assert(fitted.width <= 1920 && fitted.height <= 1080);
    // Fitting rounds each dimension down to a logical point.
    assert(fabs(fitted.width - fitted.height * 1920.0 / 1080.0) < 2);
    next(context, SK_DISPLAY_INPUT_RELEASE);
    NSPoint center = NSMakePoint(fitted.width / 2, fitted.height / 2);
    NSEvent *motion = [NSEvent mouseEventWithType:NSEventTypeMouseMoved location:center
        modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime
        windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:0 pressure:0];
    [window.contentView mouseMoved:motion];
    sk_display_event position = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
    assert(position.x == 16384 && position.y == 16384); // middle of normalized 0..32767 axes
    assert([NSApp sendAction:zoom.action to:zoom.target from:zoom]);
    next(context, SK_DISPLAY_INPUT_RELEASE);
    assert([NSApp sendAction:zoom.action to:zoom.target from:zoom]); // restore
    next(context, SK_DISPLAY_INPUT_RELEASE);
    assert(sk_display_present(context, NULL, 0, 0) == 0);
    [menu update];
    assert(!fit.enabled);
    [NSThread sleepForTimeInterval:0.2]; // settle the explicit host size actions
    int32_t width = 0, height = 0;
    assert(sk_display_next_size(context, &width, &height) == 1);
    assert(sk_display_next_size(context, &width, &height) == 0);
}
static void check_clipboard(void *context) {
    // Never read or replace the user's general pasteboard during acceptance.
    NSPasteboard *board = [NSPasteboard pasteboardWithUniqueName];
    const char *name = board.name.UTF8String;
    const uint8_t text[] = "Macedonia \xf0\x9f\x99\x82\n";
    int64_t revision = sk_clipboard_revision(name);
    assert(sk_clipboard_write(name, text, sizeof(text) - 1, revision) == 1);
    uint8_t bytes[64] = {0};
    assert(sk_clipboard_read(name, bytes, sizeof(bytes)) == sizeof(text) - 1);
    assert(memcmp(bytes, text, sizeof(text) - 1) == 0);
    assert(sk_clipboard_read(name, bytes, 2) == -1); // no truncation
    assert(sk_clipboard_write(name, text, sizeof(text) - 1, revision) == 0); // stale Copy
    const uint8_t invalid[] = {0xc0, 0x80}; // overlong NUL, invalid UTF-8
    assert(sk_clipboard_write(name, invalid, sizeof(invalid), sk_clipboard_revision(name)) == 0);
    assert(sk_clipboard_read(name, bytes, sizeof(bytes)) == sizeof(text) - 1);
    [board releaseGlobally];

    NSMenu *edit = [NSApp.mainMenu itemWithTitle:@"Edit"].submenu;
    NSMenuItem *copy = [edit itemWithTitle:@"Copy from Guest"];
    NSMenuItem *paste = [edit itemWithTitle:@"Paste to Guest"];
    assert(copy && paste && copy.keyEquivalent.length == 0 && paste.keyEquivalent.length == 0);
    sk_display_clipboard_state(context, 1, 1, 1);
    [edit update];
    assert(copy.enabled && paste.enabled);
    [NSApp sendAction:copy.action to:copy.target from:copy];
    assert(sk_display_clipboard_action(context) == SK_DISPLAY_CLIPBOARD_COPY);
    assert(sk_display_clipboard_action(context) == 0);
    [NSApp sendAction:paste.action to:paste.target from:paste];
    sk_display_clipboard_state(context, 0, 0, 2); // pause/reset revokes queued action
    assert(sk_display_clipboard_action(context) == 0);
    [edit update];
    assert(!copy.enabled && !paste.enabled);
}
static NSTextField *editable_field(NSView *view) {
    if ([view isKindOfClass:NSTextField.class] && ((NSTextField *)view).editable) return (NSTextField *)view;
    for (NSView *child in view.subviews) {
        NSTextField *field = editable_field(child);
        if (field) return field;
    }
    return nil;
}
static void check_file_paste(void *controls, NSWindow *window, NSMenu *edit) {
    NSPasteboard *board = [NSPasteboard pasteboardWithUniqueName];
    SKWindowControls *owner = (__bridge SKWindowControls *)controls;
    owner.filePasteboard = board;
    NSURL *source = [NSURL fileURLWithPath:@"/tmp/menu source.bin"];
    [board clearContents];
    assert([board writeObjects:@[source]]);
    uint32_t paste = UINT32_C(1) << SK_WINDOW_FILE_PASTE;
    sk_window_configure(controls, paste, paste, 20, 0, 0);
    NSMenuItem *item = [edit itemWithTitle:@"Paste Host File to Guest…"];
    [NSApp sendAction:item.action to:item.target from:item];
    NSWindow *sheet = window.attachedSheet;
    NSTextField *path = editable_field(sheet.contentView);
    assert(sheet && path);
    path.stringValue = @"/tmp/guest destination.bin";
    [window endSheet:sheet returnCode:NSAlertFirstButtonReturn];
    uint8_t host[64], guest[64];
    int32_t hostCount = 0, guestCount = 0;
    assert(sk_window_action(controls, host, guest, sizeof(host), &hostCount, &guestCount) == SK_WINDOW_FILE_PASTE);
    assert(hostCount == (int32_t)strlen(source.fileSystemRepresentation) &&
        memcmp(host, source.fileSystemRepresentation, (size_t)hostCount) == 0);
    const char *destination = "/tmp/guest destination.bin";
    assert(guestCount == (int32_t)strlen(destination) && memcmp(guest, destination, (size_t)guestCount) == 0);

    [NSApp sendAction:item.action to:item.target from:item];
    sheet = window.attachedSheet;
    assert(sheet);
    sk_window_configure(controls, paste, paste, 21, 0, 0);
    [window endSheet:sheet returnCode:NSAlertFirstButtonReturn];
    assert(!sk_window_has_action(controls));
    owner.filePasteboard = nil;
    [board releaseGlobally];
}
static void check_session_menus(void *context, NSWindow *window) {
    void *controls = sk_display_controls(context);
    NSMenuItem *media = [NSApp.mainMenu itemWithTitle:@"Media"];
    NSMenuItem *edit = [NSApp.mainMenu itemWithTitle:@"Edit"];
    NSMenu *view = [NSApp.mainMenu itemWithTitle:@"View"].submenu;
    NSMenuItem *serial = [view itemWithTitle:@"Serial Console"];
    NSMenuItem *display = [view itemWithTitle:@"Display"];
    assert(media.hidden && serial.hidden);
    sk_window_configure(controls, 0, 0, 1, 0, 0);
    assert(media.hidden && edit.hidden && !serial.hidden);

    uint32_t insert = UINT32_C(1) << SK_WINDOW_DVD_INSERT;
    uint32_t eject = UINT32_C(1) << SK_WINDOW_DVD_EJECT;
    uint32_t send = UINT32_C(1) << SK_WINDOW_FILE_SEND;
    sk_window_configure(controls, insert | eject | send, insert, 1, 0, 0);
    NSMenu *dvd = [media.submenu itemWithTitle:@"DVD"].submenu;
    assert(!media.hidden && dvd && ![media.submenu itemWithTitle:@"USB Disk"]);
    [dvd update];
    assert([dvd itemWithTitle:@"Insert ISO…"].enabled && ![dvd itemWithTitle:@"Eject"].enabled);
    [edit.submenu update];
    assert([edit.submenu itemWithTitle:@"Send File to Guest…"] &&
        ![edit.submenu itemWithTitle:@"Send File to Guest…"].enabled && ![edit.submenu itemWithTitle:@"Save File from Guest…"]);

    sk_window_configure(controls, insert | eject | send, eject, 1, 0, 0);
    NSMenuItem *ejectItem = [dvd itemWithTitle:@"Eject"];
    [NSApp sendAction:ejectItem.action to:ejectItem.target from:ejectItem];
    assert(sk_window_has_action(controls));
    sk_window_configure(controls, insert | eject | send, 0, 2, 0, 0);
    assert(!sk_window_has_action(controls)); // Reset revokes an action it has yet to consume.

    uint32_t folder = UINT32_C(1) << SK_WINDOW_DVD_FOLDER;
    uint32_t replace = UINT32_C(1) << SK_WINDOW_DVD_REPLACE;
    uint32_t replaceFolder = UINT32_C(1) << SK_WINDOW_DVD_REPLACE_FOLDER;
    uint32_t cancel = UINT32_C(1) << SK_WINDOW_DVD_CANCEL;
    sk_window_configure(controls, insert | eject | folder, insert | folder, 2, 0, 0);
    dvd = [media.submenu itemWithTitle:@"DVD"].submenu;
    [dvd update];
    assert([dvd itemWithTitle:@"Insert Folder…"].enabled);
    assert(![dvd itemWithTitle:@"Replace Folder…"]);
    sk_window_configure(controls, insert | eject | replace | replaceFolder | cancel, cancel, 2, 0, 0);
    dvd = [media.submenu itemWithTitle:@"DVD"].submenu;
    [dvd update];
    assert(![dvd itemWithTitle:@"Insert ISO…"]);
    assert([dvd itemWithTitle:@"Replace ISO…"] && ![dvd itemWithTitle:@"Replace ISO…"].enabled);
    assert([dvd itemWithTitle:@"Replace Folder…"] && ![dvd itemWithTitle:@"Replace Folder…"].enabled);
    NSMenuItem *cancelItem = [dvd itemWithTitle:@"Cancel Preparation"];
    assert(cancelItem.enabled);
    [NSApp sendAction:cancelItem.action to:cancelItem.target from:cancelItem];
    uint8_t host[8], guest[8];
    int32_t hostCount = 0, guestCount = 0;
    assert(sk_window_action(controls, host, guest, sizeof(host), &hostCount, &guestCount) == SK_WINDOW_DVD_CANCEL);
    assert(hostCount == 0 && guestCount == 0);

    NSView *graphics = window.contentView;
    NSRect frame = window.frame;
    [NSApp sendAction:serial.action to:serial.target from:serial];
    assert(sk_window_serial_active(controls) && serial.state == NSControlStateValueOn);
    assert(window.contentView != graphics && [window.contentView isKindOfClass:NSScrollView.class]);
    NSTextView *text = (NSTextView *)((NSScrollView *)window.contentView).documentView;
    const uint8_t output[] = "shell$ ";
    const uint8_t colors[] = {2, 2, 2, 2, 2, 0, 0};
    sk_window_serial_render(controls, output, sizeof(output) - 1, colors, sizeof(colors));
    assert([text.string isEqualToString:@"shell$ "]);
    assert([[text.textStorage attribute:NSForegroundColorAttributeName atIndex:0 effectiveRange:NULL]
        isEqual:NSColor.systemGreenColor]);
    [text keyDown:key(window, NSEventTypeKeyDown, 0, 0, NO)];
    uint8_t bytes[8];
    assert(sk_window_serial_input(controls, bytes, sizeof(bytes)) == 1 && bytes[0] == 'a');
    [text keyDown:key(window, NSEventTypeKeyDown, 0, 0, NO)];
    [NSApp sendAction:display.action to:display.target from:display];
    assert(window.contentView == graphics && !sk_window_serial_active(controls));
    assert(NSEqualRects(frame, window.frame));
    assert(display.state == NSControlStateValueOn && sk_window_serial_input(controls, bytes, sizeof(bytes)) == 0);
    sk_window_configure(controls, 0, 0, 3, 1, 0);
    assert(media.hidden && !edit.hidden);
    check_file_paste(controls, window, edit.submenu);
}
static void check_folder_progress(void) {
    void *progress = sk_folder_progress_begin();
    assert(progress);
    const uint8_t message[] = "Copying folder contents";
    assert(sk_folder_progress_poll(progress, message, sizeof(message) - 1, 4, 8) == 0);
    NSWindow *panel = nil;
    for (NSWindow *window in NSApp.windows) {
        if ([window.title isEqualToString:@"Preparing Folder Media"]) panel = window;
    }
    assert(panel && panel.visible);
    NSProgressIndicator *bar = nil;
    NSButton *cancel = nil;
    for (NSView *view in panel.contentView.subviews) {
        if ([view isKindOfClass:NSProgressIndicator.class]) bar = (NSProgressIndicator *)view;
        if ([view isKindOfClass:NSButton.class]) cancel = (NSButton *)view;
    }
    assert(bar && !bar.indeterminate && bar.doubleValue == 4 && bar.maxValue == 8);
    assert(cancel);
    [cancel performClick:nil];
    assert(sk_folder_progress_poll(progress, message, sizeof(message) - 1, 4, 8) == 1);
    sk_folder_progress_end(progress);
    assert(!panel.visible);
}
// The getter returns an AppKit snapshot, not the installed object, so the icon
// is identified by its size in points. The check below requires the generic
// executable icon (128 points on macOS 26) to differ from the image's size.
static BOOL icon_has_size(NSSize expected) {
    return NSEqualSizes(NSApp.applicationIconImage.size, expected);
}
static void check_application_icon(const char *path) {
    // This mode never opens a window or sets the Regular activation policy,
    // so no Dock tile appears; the application icon property still updates.
    [NSApplication sharedApplication];
    NSData *file = [NSData dataWithContentsOfFile:@(path)];
    assert(file.length > 0 && file.length <= INT32_MAX);
    const uint8_t *image = file.bytes;
    int32_t count = (int32_t)file.length;
    NSSize expected = [[NSImage alloc] initWithData:file].size;
    NSSize generic = NSApp.applicationIconImage.size;
    assert(expected.width > 0 && !NSEqualSizes(expected, generic));

    // Deliberately invalid inputs, each rejected before replacing the icon:
    // no bytes, a negative length, text that no NSImage representation reads,
    // and only the 8-byte PNG signature (the IHDR header chunk is missing).
    const uint8_t text[] = "Skopje, Macedonia";
    const int32_t png_signature_bytes = 8;
    assert(sk_application_set_icon(NULL, count) == 0);
    assert(sk_application_set_icon(image, 0) == 0);
    assert(sk_application_set_icon(image, -1) == 0);
    assert(sk_application_set_icon(text, sizeof(text) - 1) == 0);
    assert(sk_application_set_icon(image, png_signature_bytes) == 0);
    assert(icon_has_size(generic));

    // AppKit is main-thread only; another thread is refused, not installed.
    __block int32_t background = -1;
    dispatch_semaphore_t finished = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
        background = sk_application_set_icon(image, count);
        dispatch_semaphore_signal(finished);
    });
    dispatch_semaphore_wait(finished, DISPATCH_TIME_FOREVER);
    assert(background == 0 && icon_has_size(generic));

    assert(sk_application_set_icon(image, count) == 1);
    assert(icon_has_size(expected));
    // A later invalid image must keep the installed icon, not restore the generic one.
    assert(sk_application_set_icon(text, sizeof(text) - 1) == 0);
    assert(icon_has_size(expected));
}
int main(int argc, char **argv) {
    __weak id releasedOwner = nil;
    if (argc == 3 && strcmp(argv[1], "--application-icon") == 0) {
        @autoreleasepool { check_application_icon(argv[2]); }
        puts("AppKit: application icon installed from the embedded image; invalid, empty and off-main-thread icons refused");
        return 0;
    }
    @autoreleasepool {
        // Exercise real autosave/restore without inheriting or leaving behind a
        // developer's prior test window geometry. App bundles have their own
        // preference domains, separate from this test executable.
        NSString *frameKey = @"NSWindow Frame SkopjemuGuestDisplay";
        id previousFrame = [NSUserDefaults.standardUserDefaults objectForKey:frameKey];
        [NSUserDefaults.standardUserDefaults removeObjectForKey:frameKey];
        check_window_preferences();
        check_pinned_window();
        void *context = sk_display_open(SK_DISPLAY_SCALING_FIT);
        assert(context);
        check_clipboard(context);
        if (argc == 2 && strcmp(argv[1], "--clipboard-only") == 0) {
            sk_display_close(context);
            if (previousFrame) [NSUserDefaults.standardUserDefaults setObject:previousFrame forKey:frameKey];
            else [NSUserDefaults.standardUserDefaults removeObjectForKey:frameKey];
            return 0;
        }
        // Becoming key is asynchronous and depends on the desktop focus policy;
        // discovery must not require stealing focus from the user's application.
        NSWindow *window = nil;
        for (NSWindow *candidate in NSApp.windows) {
            if ([candidate.title isEqualToString:@"Skopjemu — Guest display"]) window = candidate;
        }
        assert(window && window.isVisible);
        if (argc == 2 && strcmp(argv[1], "--session-menus") == 0) {
            check_session_menus(context, window);
            check_folder_progress();
            sk_display_close(context);
            if (previousFrame) [NSUserDefaults.standardUserDefaults setObject:previousFrame forKey:frameKey];
            else [NSUserDefaults.standardUserDefaults removeObjectForKey:frameKey];
            return 0;
        }
        check_refresh(context, window);
        int32_t requestedWidth = 0, requestedHeight = 0;
        assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 0);
        check_window_controls(context, window);
        // Four distinct corners detect BGRA/RGBA swaps and vertical inversion.
        uint8_t pixels[] = {0,0,255,0, 0,255,0,0, 255,0,0,0, 255,255,255,0};
        assert(sk_display_present(context, pixels, 2, 2) == 0);
        memset(pixels, 0, sizeof(pixels)); // adapter must retain a COPY
        assert(sk_display_poll(context) == 0);
        [window setContentSize:NSMakeSize(400, 400)];
        NSBitmapImageRep *image = capture(window.contentView);
        NSInteger width = image.pixelsWide, height = image.pixelsHigh;
        assert(width > 0 && height > 0); // a real desktop/window service is required
        color(image, width / 4, height / 4, 255, 0, 0);
        color(image, 3 * width / 4, height / 4, 0, 255, 0);
        color(image, width / 4, 3 * height / 4, 0, 0, 255);
        color(image, 3 * width / 4, 3 * height / 4, 255, 255, 255);
        [window setContentSize:NSMakeSize(600, 300)];
        // Native changes are coalesced and use content points, not Retina backing
        // pixels or the currently presented 2x2 image. Settling never blocks poll.
        assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 0);
        [NSThread sleepForTimeInterval:0.2];
        assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 1);
        assert(requestedWidth == 600 && requestedHeight == 300);
        assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 0);
        image = capture(window.contentView);
        color(image, 1, image.pixelsHigh / 2, 0, 0, 0); // letterbox survives resize
        check_input(context, window);
        check_relative_input(context, window);
        check_absolute_capture(context, window);
        // A new 2:1 guest mode fills the resized view. Pointer positions must
        // follow this image rectangle rather than the previous square/letterbox.
        uint8_t widePixels[4 * 2 * 4] = {0};
        assert(sk_display_present(context, widePixels, 4, 2) == 0);
        NSEvent *quarter = [NSEvent mouseEventWithType:NSEventTypeMouseMoved
            location:NSMakePoint(150, 225) modifierFlags:0 timestamp:NSProcessInfo.processInfo.systemUptime
            windowNumber:window.windowNumber context:nil eventNumber:0 clickCount:0 pressure:0];
        [window.contentView mouseMoved:quarter];
        sk_display_event moved = next(context, SK_DISPLAY_INPUT_ABSOLUTE);
        assert(moved.x == 8192 && moved.y == 8192); // quarter of the NEW image
        assert(sk_display_next_size(context, &requestedWidth, &requestedHeight) == 0);
        check_tiles_and_cursor(context, window);
        check_layer_reuse(context, window);
        assert(sk_display_present(context, NULL, 0, 0) == 0);
        image = capture(window.contentView);
        color(image, image.pixelsWide / 2, image.pixelsHigh / 2, 0, 0, 0);
        // Close while captured must restore the host immediately, before join.
        assert(sk_display_present(context, widePixels, 4, 2) == 0);
        sk_display_input_state(context, 1, 1, 20);
        begin_capture(context, window);
        // Native close reports a request; it must not terminate the process or
        // release the presenter while the Yugo worker could still be running.
        [window performClose:nil];
        assert(!is_captured(window));
        assert(![[(NSObject *)window.delegate valueForKey:@"mouseDisconnected"] boolValue]);
        assert(sk_display_poll(context) == 1);
        releasedOwner = window.delegate;
        sk_display_close(context);
        if (previousFrame) [NSUserDefaults.standardUserDefaults setObject:previousFrame forKey:frameKey];
        else [NSUserDefaults.standardUserDefaults removeObjectForKey:frameKey];
        puts("AppKit: pinned native pixels/modes/menus, opt-in sizing/restore, pixels, resize/letterbox, key/modifier/repeat, absolute/relative mouse capture, focus/pause/reset/overflow release, clear, close");
    }
    // Drain temporary delegate references before checking the ownership cycle.
    assert(!releasedOwner);
    return 0;
}
