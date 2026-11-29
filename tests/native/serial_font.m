// Exercise production AppKit font actions without booting a guest. Preferences
// belong to this test executable's domain; preserve any previous test choice.
#import <AppKit/AppKit.h>
#import "window_controls_objc.h"
#include <assert.h>
#include <stdio.h>

static NSString *const preferenceKey = @"SkopjemuSerialFont";

@interface ConsoleFixture : NSObject
@property(nonatomic, strong) NSWindow *window;
@property(nonatomic, strong) NSView *graphics;
@property(nonatomic, strong) SKWindowControls *controls;
@property(nonatomic, strong) NSMenu *menu;
- (void)action:(NSString *)title;
- (NSTextView *)text;
@end

@implementation ConsoleFixture
- (instancetype)init {
    self = [super init];
    if (!self) return nil;
    // A small pinned guest window deliberately differs from the console grid.
    _window = [[NSWindow alloc] initWithContentRect:NSMakeRect(100, 100, 320, 200)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
        backing:NSBackingStoreBuffered defer:NO];
    _window.releasedWhenClosed = NO;
    _window.title = @"Skopjemu — Console typography test";
    _window.contentMinSize = NSMakeSize(320, 200);
    _window.contentMaxSize = NSMakeSize(320, 200);
    _graphics = _window.contentView;
    _menu = [[NSMenu alloc] initWithTitle:@"Test"];
    NSMenuItem *edit = [_menu addItemWithTitle:@"Edit" action:NULL keyEquivalent:@""];
    edit.submenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    _controls = [[SKWindowControls alloc] initWithWindow:_window graphics:_graphics
        focus:_graphics menu:_menu before:nil after:nil];
    sk_window_configure((__bridge void *)_controls, 0, 0, 1, 0, 0);
    NSApp.mainMenu = _menu;
    [_window makeKeyAndOrderFront:nil];
    return self;
}
- (void)dealloc { [_window close]; }
- (void)action:(NSString *)title {
    NSMenu *view = [self.menu itemWithTitle:@"View"].submenu;
    NSMenuItem *item = [view itemWithTitle:title];
    assert(item && !item.hidden);
    assert([NSApp sendAction:item.action to:item.target from:item]);
}
- (NSTextView *)text {
    assert([self.window.contentView isKindOfClass:NSScrollView.class]);
    return (NSTextView *)((NSScrollView *)self.window.contentView).documentView;
}
@end

static void render(ConsoleFixture *fixture, NSString *text) {
    NSData *bytes = [text dataUsingEncoding:NSUTF8StringEncoding];
    // One green prefix, independently checking that font changes retain SGR.
    const uint8_t colors[] = {2, 2, 2, 2, 2};
    sk_window_serial_render((__bridge void *)fixture.controls, bytes.bytes, (int32_t)bytes.length,
        colors, sizeof(colors));
}
static void expect_style(NSTextView *text, NSFont *font) {
    assert([text.font.fontName isEqualToString:font.fontName] && text.font.pointSize == font.pointSize);
    NSDictionary *first = [text.textStorage attributesAtIndex:0 effectiveRange:NULL];
    NSDictionary *last = [text.textStorage attributesAtIndex:text.string.length - 1 effectiveRange:NULL];
    assert([first[NSFontAttributeName] isEqual:font] && [last[NSFontAttributeName] isEqual:font]);
    assert([(NSParagraphStyle *)first[NSParagraphStyleAttributeName] lineSpacing] == 2);
    assert([first[NSForegroundColorAttributeName] isEqual:NSColor.systemGreenColor]);
    assert([first[NSLigatureAttributeName] isEqual:@0] && [first[NSKernAttributeName] isEqual:@0]);
}
static NSEvent *shortcut(ConsoleFixture *fixture, NSString *character, NSEventModifierFlags modifiers) {
    return [NSEvent keyEventWithType:NSEventTypeKeyDown location:NSZeroPoint modifierFlags:modifiers
        timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:fixture.window.windowNumber
        context:nil characters:character charactersIgnoringModifiers:character isARepeat:NO keyCode:0];
}
static void panel_font(NSFont *font) {
    NSFontManager *manager = NSFontManager.sharedFontManager;
    NSFontPanel *panel = [manager fontPanel:NO];
    assert(panel.isVisible);
    [panel setPanelFont:font isMultiple:NO];
    // Exercise the actual manager-to-target route, including panel conversion.
    [manager modifyFontViaPanel:panel];
}
static void check_grid(ConsoleFixture *fixture) {
    NSString *row = [@"" stringByPaddingToLength:80 withString:@"M" startingAtIndex:0];
    NSMutableArray *rows = [NSMutableArray array];
    for (NSUInteger index = 0; index < 24; ++index) [rows addObject:row];
    render(fixture, [rows componentsJoinedByString:@"\n"]);
    NSTextView *text = fixture.text;
    [text.layoutManager ensureLayoutForTextContainer:text.textContainer];
    NSRect ink = [text.layoutManager usedRectForTextContainer:text.textContainer];
    NSSize viewport = text.enclosingScrollView.contentSize;
    assert(NSMaxX(ink) + 2 * text.textContainerInset.width <= viewport.width);
    assert(NSMaxY(ink) + 2 * text.textContainerInset.height <= viewport.height);
}
static void check_fonts(const char *previewPath) {
    ConsoleFixture *fixture = [ConsoleFixture new];
    NSRect guestFrame = fixture.window.frame;
    NSWindowStyleMask guestStyle = fixture.window.styleMask;
    NSSize guestMinimum = fixture.window.contentMinSize;
    NSSize guestMaximum = fixture.window.contentMaxSize;
    [fixture action:@"Serial Console"];
    NSTextView *text = fixture.text;
    NSFont *defaultFont = [NSFont monospacedSystemFontOfSize:14 weight:NSFontWeightRegular];
    assert([text.font isEqual:defaultFont]);
    check_grid(fixture);
    render(fixture, @"shell$ printf 'Hello, Macedonia!\\n'\nHello, Macedonia!\n0123456789  Il1| O0 {} [] <> != ->\n");
    expect_style(text, defaultFont);
    if (previewPath) {
        [fixture.window displayIfNeeded];
        NSView *view = fixture.window.contentView;
        NSBitmapImageRep *bitmap = [view bitmapImageRepForCachingDisplayInRect:view.bounds];
        [view cacheDisplayInRect:view.bounds toBitmapImageRep:bitmap];
        NSData *png = [bitmap representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
        assert([png writeToFile:@(previewPath) atomically:YES]);
    }

    text.selectedRange = NSMakeRange(0, 5);
    [fixture action:@"Larger Text"];
    assert(text.font.pointSize == 15 && NSEqualRanges(text.selectedRange, NSMakeRange(0, 5)));
    expect_style(text, [NSFont monospacedSystemFontOfSize:15 weight:NSFontWeightRegular]);
    assert([text performKeyEquivalent:shortcut(fixture, @"=", NSEventModifierFlagCommand)]);
    assert(text.font.pointSize == 16);
    assert([text performKeyEquivalent:shortcut(fixture, @"+", NSEventModifierFlagCommand | NSEventModifierFlagShift)]);
    assert(text.font.pointSize == 17);
    assert([text performKeyEquivalent:shortcut(fixture, @"-", NSEventModifierFlagCommand)]);
    assert(text.font.pointSize == 16);
    uint8_t input[8];
    assert(sk_window_serial_input((__bridge void *)fixture.controls, input, sizeof(input)) == 0);

    [fixture action:@"Console Font…"];
    NSFont *chosen = [NSFont fontWithName:@"Menlo-Regular" size:18];
    assert(chosen && chosen.isFixedPitch);
    panel_font(chosen);
    expect_style(text, chosen);
    render(fixture, @"shell$ output after changing the font\nSecond row");
    expect_style(text, chosen);
    panel_font([NSFont systemFontOfSize:18]); // Proportional faces cannot break columns.
    expect_style(text, chosen);
    panel_font([NSFont fontWithName:@"Menlo-Regular" size:72]); // Beyond the console's 48-point limit.
    expect_style(text, chosen);

    [fixture action:@"Display"];
    assert(NSEqualRects(fixture.window.frame, guestFrame));
    assert(fixture.window.styleMask == guestStyle);
    assert(NSEqualSizes(fixture.window.contentMinSize, guestMinimum));
    assert(NSEqualSizes(fixture.window.contentMaxSize, guestMaximum));
    assert(![NSFontManager.sharedFontManager fontPanel:NO].isVisible);
    assert(NSFontManager.sharedFontManager.target == nil);
    NSMenu *viewMenu = [fixture.menu itemWithTitle:@"View"].submenu;
    assert([viewMenu itemWithTitle:@"Larger Text"].hidden);
    assert(![viewMenu performKeyEquivalent:shortcut(fixture, @"+", NSEventModifierFlagCommand)]);
    [fixture action:@"Serial Console"];
    expect_style(fixture.text, chosen);
    check_grid(fixture);

    // A new view loads the persisted face/size instead of retaining an old object.
    [fixture.window orderOut:nil];
    ConsoleFixture *reopened = [ConsoleFixture new];
    [reopened action:@"Serial Console"];
    render(reopened, @"shell$ new window");
    expect_style(reopened.text, chosen);
    [reopened action:@"Default Console Font"];
    expect_style(reopened.text, defaultFont);
    // More one-point steps than the entire supported 8–48-point interval.
    const NSUInteger saturationSteps = 60;
    for (NSUInteger index = 0; index < saturationSteps; ++index) [reopened action:@"Smaller Text"];
    assert(reopened.text.font.pointSize == 8);
    NSMenu *reopenedMenu = [reopened.menu itemWithTitle:@"View"].submenu;
    [reopenedMenu update];
    assert(![reopenedMenu itemWithTitle:@"Smaller Text"].enabled);
    for (NSUInteger index = 0; index < saturationSteps; ++index) [reopened action:@"Larger Text"];
    assert(reopened.text.font.pointSize == 48);
    [reopenedMenu update];
    assert(![reopenedMenu itemWithTitle:@"Larger Text"].enabled);
    [reopened action:@"Console Font…"];
    [reopened.window close];
    assert(![NSFontManager.sharedFontManager fontPanel:NO].isVisible);
    assert(NSFontManager.sharedFontManager.target == nil);
}
static void check_invalid_preferences(void) {
    NSArray *invalid = @[@"not a dictionary", @{@"name": @12, @"size": @14},
        @{@"name": @"Menlo-Regular", @"size": @"large"},
        @{@"name": @"Menlo-Regular", @"size": @0},
        @{@"name": @"Menlo-Regular", @"size": @1000},
        @{@"name": @"Skopjemu-Deliberately-Missing-Font", @"size": @18},
        @{@"name": @"Helvetica", @"size": @18}];
    for (id preference in invalid) {
        @autoreleasepool {
            [NSUserDefaults.standardUserDefaults setObject:preference forKey:preferenceKey];
            ConsoleFixture *fixture = [ConsoleFixture new];
            [fixture action:@"Serial Console"];
            assert([fixture.text.font isEqual:[NSFont monospacedSystemFontOfSize:14 weight:NSFontWeightRegular]]);
        }
    }
}
int main(int argc, char **argv) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
        [NSApp finishLaunching];
        id previous = [NSUserDefaults.standardUserDefaults objectForKey:preferenceKey];
        [NSUserDefaults.standardUserDefaults removeObjectForKey:preferenceKey];
        check_fonts(argc == 2 ? argv[1] : NULL);
        check_invalid_preferences();
        if (previous) [NSUserDefaults.standardUserDefaults setObject:previous forKey:preferenceKey];
        else [NSUserDefaults.standardUserDefaults removeObjectForKey:preferenceKey];
    }
    puts("Console font: native picker, sizing, shortcuts, colors, persistence, bounds and guest geometry passed");
    return 0;
}
