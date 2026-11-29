#import "window_controls_objc.h"
#include <math.h>

static const NSUInteger pathCapacity = 4096; // Larger than the guest-agent path limit.
static const NSUInteger serialInputCapacity = 4096; // One bounded session submission.
static const NSUInteger actionCapacity = 16;
static const CGFloat defaultConsoleFontSize = 14;
static const CGFloat minimumConsoleFontSize = 8;
static const CGFloat maximumConsoleFontSize = 48;
static const CGFloat consoleFontSizeStep = 1;
static const CGFloat consoleLineSpacing = 2; // Extra points between text rows.
static const CGFloat consoleTextInset = 8; // Points on each side of the text.
// Match frontend.terminal's fixed grid; serial has no resize negotiation.
static const NSUInteger consoleColumns = 80;
static const NSUInteger consoleRows = 24;
static NSString *const consoleFontPreference = @"SkopjemuSerialFont";
// System font PostScript names are private to macOS; persist a stable choice.
static NSString *const systemConsoleFontName = @"system-monospace";

static NSFont *system_console_font(CGFloat size) {
    return [NSFont monospacedSystemFontOfSize:size weight:NSFontWeightRegular];
}
static BOOL valid_console_font(NSFont *font) {
    if (!font || !isfinite(font.pointSize) || font.pointSize < minimumConsoleFontSize ||
        font.pointSize > maximumConsoleFontSize) return NO;
    // The system's UI monospace face need not advertise the fixed-pitch trait.
    return font.isFixedPitch || [font.fontName isEqualToString:system_console_font(font.pointSize).fontName];
}
static NSFont *saved_console_font(void) {
    id saved = [NSUserDefaults.standardUserDefaults objectForKey:consoleFontPreference];
    if ([saved isKindOfClass:NSDictionary.class]) {
        id name = saved[@"name"];
        id size = saved[@"size"];
        if ([name isKindOfClass:NSString.class] && [size isKindOfClass:NSNumber.class]) {
            CGFloat points = [size doubleValue];
            if (isfinite(points) && points >= minimumConsoleFontSize && points <= maximumConsoleFontSize) {
                NSFont *font = [name isEqualToString:systemConsoleFontName] ? system_console_font(points) :
                    [NSFont fontWithName:name size:points];
                if (valid_console_font(font)) return font;
            }
        }
    }
    // A removed font or invalid preference must not make the console unusable.
    return system_console_font(defaultConsoleFontSize);
}

@interface SKSerialText : NSTextView <NSFontChanging>
@property(nonatomic, strong) NSMutableData *input;
@property(nonatomic, strong) NSFont *consoleFont;
- (void)sendText:(NSString *)text;
- (NSDictionary<NSAttributedStringKey, id> *)fontAttributes;
- (void)applyConsoleFont:(NSFont *)font;
- (void)showConsoleFont:(id)sender;
- (void)largerText:(id)sender;
- (void)smallerText:(id)sender;
- (void)resetConsoleFont:(id)sender;
- (void)endFontSelection;
- (NSSize)gridSize;
@end

@implementation SKSerialText
- (NSDictionary<NSAttributedStringKey, id> *)fontAttributes {
    NSMutableParagraphStyle *paragraph = [[NSMutableParagraphStyle alloc] init];
    paragraph.lineSpacing = consoleLineSpacing;
    // Terminal columns must not acquire typographic ligatures or kerning.
    return @{NSFontAttributeName: self.consoleFont, NSParagraphStyleAttributeName: paragraph,
        NSLigatureAttributeName: @0, NSKernAttributeName: @0};
}
- (void)applyConsoleFont:(NSFont *)font {
    NSRect visible = self.enclosingScrollView.contentView.documentVisibleRect;
    BOOL follow = NSMaxY(visible) >= NSMaxY(self.bounds) - self.font.pointSize * 2;
    self.consoleFont = font;
    self.font = font;
    NSDictionary *attributes = [self fontAttributes];
    self.defaultParagraphStyle = attributes[NSParagraphStyleAttributeName];
    // Change the entire console, retaining ANSI colors and the user's selection.
    [self.textStorage addAttributes:attributes range:NSMakeRange(0, self.textStorage.length)];
    [self sizeToFit];
    if (follow) [self scrollRangeToVisible:NSMakeRange(self.textStorage.length, 0)];
    else [self scrollPoint:visible.origin];
}
- (NSSize)gridSize {
    CGFloat advance = [@"M" sizeWithAttributes:[self fontAttributes]].width;
    CGFloat lineHeight = [self.layoutManager defaultLineHeightForFont:self.consoleFont] + consoleLineSpacing;
    CGFloat horizontalMargin = self.textContainerInset.width + self.textContainer.lineFragmentPadding;
    return NSMakeSize(ceil(consoleColumns * advance + 2 * horizontalMargin),
        ceil(consoleRows * lineHeight + 2 * self.textContainerInset.height));
}
- (void)chooseConsoleFont:(NSFont *)font {
    if (!self.window.isVisible || !valid_console_font(font)) {
        NSBeep();
        return;
    }
    [self applyConsoleFont:font];
    NSString *name = [font.fontName isEqualToString:system_console_font(font.pointSize).fontName] ?
        systemConsoleFontName : font.fontName;
    [NSUserDefaults.standardUserDefaults setObject:@{@"name": name, @"size": @(font.pointSize)}
        forKey:consoleFontPreference];
    [NSFontManager.sharedFontManager setSelectedFont:font isMultiple:NO];
}
- (void)largerText:(id)sender {
    (void)sender;
    CGFloat size = MIN(maximumConsoleFontSize, self.consoleFont.pointSize + consoleFontSizeStep);
    [self chooseConsoleFont:[NSFontManager.sharedFontManager convertFont:self.consoleFont toSize:size]];
}
- (void)smallerText:(id)sender {
    (void)sender;
    CGFloat size = MAX(minimumConsoleFontSize, self.consoleFont.pointSize - consoleFontSizeStep);
    [self chooseConsoleFont:[NSFontManager.sharedFontManager convertFont:self.consoleFont toSize:size]];
}
- (void)resetConsoleFont:(id)sender {
    (void)sender;
    [self chooseConsoleFont:system_console_font(defaultConsoleFontSize)];
}
- (BOOL)validateMenuItem:(NSMenuItem *)item {
    if (item.action == @selector(largerText:)) return self.consoleFont.pointSize < maximumConsoleFontSize;
    if (item.action == @selector(smallerText:)) return self.consoleFont.pointSize > minimumConsoleFontSize;
    if (item.action == @selector(showConsoleFont:) || item.action == @selector(resetConsoleFont:)) return YES;
    return [super validateMenuItem:item];
}
- (NSFontPanelModeMask)validModesForFontPanel:(NSFontPanel *)panel {
    (void)panel;
    // ANSI output owns colors; the host picker changes only face and size.
    return NSFontPanelModeMaskFace | NSFontPanelModeMaskSize | NSFontPanelModeMaskCollection;
}
- (void)showConsoleFont:(id)sender {
    if (!self.window.isVisible) return;
    NSFontManager *manager = NSFontManager.sharedFontManager;
    manager.target = self;
    [manager setSelectedFont:self.consoleFont isMultiple:NO];
    // NSFontManager's old filtering delegate is no longer called. Offer a
    // process-local collection instead, and validate every chosen face below.
    NSFontDescriptor *monospace = [NSFontDescriptor fontDescriptorWithFontAttributes:
        @{NSFontTraitsAttribute: @{NSFontSymbolicTrait: @(NSFontMonoSpaceTrait)}}];
    NSFontCollection *collection = [NSFontCollection fontCollectionWithDescriptors:@[monospace]];
    [NSFontCollection showFontCollection:collection withName:@"Console Monospace"
        visibility:NSFontCollectionVisibilityProcess error:NULL];
    NSFontPanel *panel = [manager fontPanel:YES];
    panel.title = @"Serial Console Font";
    NSTextField *hint = [NSTextField labelWithString:@"Use Console Monospace for fixed-width fonts (8–48 pt)."];
    [hint sizeToFit];
    panel.accessoryView = hint;
    [manager orderFrontFontPanel:sender];
}
- (void)changeFont:(NSFontManager *)sender {
    NSFont *font = [sender convertFont:self.consoleFont];
    [self chooseConsoleFont:font];
    [NSFontManager.sharedFontManager setSelectedFont:self.consoleFont isMultiple:NO];
}
- (void)endFontSelection {
    NSFontManager *manager = NSFontManager.sharedFontManager;
    if (manager.target != self) return;
    manager.target = nil;
    NSFontPanel *panel = [manager fontPanel:NO];
    panel.accessoryView = nil;
    [panel orderOut:nil];
}
- (void)sendText:(NSString *)text {
    NSData *bytes = [text dataUsingEncoding:NSUTF8StringEncoding];
    if (!bytes.length) return;
    if (bytes.length > serialInputCapacity - self.input.length) {
        NSBeep();
        return;
    }
    [self.input appendData:bytes];
}
- (void)paste:(id)sender {
    (void)sender;
    NSString *text = [NSPasteboard.generalPasteboard stringForType:NSPasteboardTypeString];
    if (text) [self sendText:text];
}
- (BOOL)performKeyEquivalent:(NSEvent *)event {
    NSEventModifierFlags modifiers = event.modifierFlags & NSEventModifierFlagDeviceIndependentFlagsMask;
    if (modifiers == NSEventModifierFlagCommand ||
        modifiers == (NSEventModifierFlagCommand | NSEventModifierFlagShift)) {
        NSString *character = event.charactersIgnoringModifiers;
        if ([character isEqualToString:@"+"] || [character isEqualToString:@"="]) {
            [self largerText:nil];
            return YES;
        }
        if ([character isEqualToString:@"-"]) {
            [self smallerText:nil];
            return YES;
        }
    }
    if (modifiers == NSEventModifierFlagCommand) {
        if ([event.charactersIgnoringModifiers isEqualToString:@"c"]) { [self copy:nil]; return YES; }
        if ([event.charactersIgnoringModifiers isEqualToString:@"v"]) { [self paste:nil]; return YES; }
    }
    return [super performKeyEquivalent:event];
}
- (void)keyDown:(NSEvent *)event {
    NSString *text = event.characters;
    if (!text.length) return;
    switch ([text characterAtIndex:0]) {
        case NSUpArrowFunctionKey: text = @"\033[A"; break;
        case NSDownArrowFunctionKey: text = @"\033[B"; break;
        case NSRightArrowFunctionKey: text = @"\033[C"; break;
        case NSLeftArrowFunctionKey: text = @"\033[D"; break;
        case NSHomeFunctionKey: text = @"\033[H"; break;
        case NSEndFunctionKey: text = @"\033[F"; break;
        case NSDeleteFunctionKey: text = @"\033[3~"; break;
        case NSPageUpFunctionKey: [self pageUp:nil]; return;
        case NSPageDownFunctionKey: [self pageDown:nil]; return;
        default:
            if ([text characterAtIndex:0] >= 0xf700 && [text characterAtIndex:0] <= 0xf8ff) return;
    }
    [self sendText:text];
}
@end

@interface SKWindowAction : NSObject
@property(nonatomic) int32_t kind;
@property(nonatomic, strong) NSData *host;
@property(nonatomic, strong) NSData *guest;
@end
@implementation SKWindowAction
@end

@interface SKWindowControls () <NSMenuItemValidation, NSOpenSavePanelDelegate>
@property(nonatomic, weak) NSWindow *window;
@property(nonatomic, strong) NSView *graphics;
@property(nonatomic, strong) NSView *focus;
@property(nonatomic, strong) NSMenuItem *mediaItem;
@property(nonatomic, strong) NSMenuItem *displayItem;
@property(nonatomic, strong) NSMenuItem *serialItem;
@property(nonatomic, strong) NSMenuItem *viewSeparator;
@property(nonatomic, strong) NSMenuItem *viewItem;
@property(nonatomic, strong) NSArray<NSMenuItem *> *consoleFontItems;
@property(nonatomic, strong) NSMenuItem *editItem;
@property(nonatomic, strong) NSArray<NSMenuItem *> *clipboardItems;
@property(nonatomic, strong) SKSerialText *terminal;
@property(nonatomic, strong) NSScrollView *scroll;
@property(nonatomic, copy) void (^before)(void);
@property(nonatomic, copy) void (^after)(void);
@property(nonatomic) BOOL serialActive;
@property(nonatomic) uint64_t serialRevision;
@property(nonatomic) uint32_t visible;
@property(nonatomic) uint32_t enabled;
@property(nonatomic) uint64_t generation;
@property(nonatomic) BOOL clipboard;
@property(nonatomic) BOOL installer;
@property(nonatomic) BOOL sheetOpen;
@property(nonatomic, strong) NSMutableArray<SKWindowAction *> *actions;
@property(nonatomic, strong) NSMutableDictionary<NSNumber *, NSString *> *status;
@property(nonatomic) NSRect graphicsFrame;
@property(nonatomic) NSWindowStyleMask graphicsStyle;
@property(nonatomic) NSWindowCollectionBehavior graphicsCollection;
@property(nonatomic) NSSize graphicsMin;
@property(nonatomic) NSSize graphicsMax;
@property(nonatomic, copy) NSString *graphicsAutosave;
@property(nonatomic) BOOL consoleGeometry;
@end

static uint32_t action_bit(int32_t action) { return UINT32_C(1) << action; }
static NSString *utf8(const uint8_t *bytes, int32_t count) {
    return count > 0 ? [[NSString alloc] initWithBytes:bytes length:(NSUInteger)count encoding:NSUTF8StringEncoding] : @"";
}
static NSData *host_path(NSURL *url) {
    const char *path = url.isFileURL ? url.fileSystemRepresentation : NULL;
    return path ? [NSData dataWithBytes:path length:strlen(path)] : nil;
}

@implementation SKWindowControls
- (instancetype)initWithWindow:(NSWindow *)window graphics:(NSView *)graphics
                         focus:(NSView *)focus menu:(NSMenu *)menu
                        before:(void (^)(void))before after:(void (^)(void))after {
    self = [super init];
    if (!self) return nil;
    _window = window;
    [NSNotificationCenter.defaultCenter addObserver:self selector:@selector(consoleWindowWillClose:)
        name:NSWindowWillCloseNotification object:window];
    _graphics = graphics;
    _focus = focus;
    _before = [before copy];
    _after = [after copy];
    _status = [NSMutableDictionary dictionary];
    _actions = [NSMutableArray array];
    _editItem = [menu itemWithTitle:@"Edit"];
    _clipboardItems = _editItem.submenu.itemArray;
    _clipboard = YES; // Legacy adapter fixtures configure their own availability.
    NSMenuItem *viewItem = [menu itemWithTitle:@"View"];
    if (!viewItem) {
        viewItem = [[NSMenuItem alloc] initWithTitle:@"View" action:NULL keyEquivalent:@""];
        viewItem.submenu = [[NSMenu alloc] initWithTitle:@"View"];
        [menu addItem:viewItem];
    } else {
        _viewSeparator = [NSMenuItem separatorItem];
        _viewSeparator.hidden = YES;
        [viewItem.submenu insertItem:_viewSeparator atIndex:0];
    }
    _viewItem = viewItem;
    _displayItem = [viewItem.submenu insertItemWithTitle:@"Display" action:@selector(showDisplay:) keyEquivalent:@"" atIndex:0];
    _serialItem = [viewItem.submenu insertItemWithTitle:@"Serial Console" action:@selector(showSerial:) keyEquivalent:@"" atIndex:1];
    _displayItem.target = self;
    _serialItem.target = self;
    _displayItem.state = NSControlStateValueOn;
    _displayItem.hidden = YES;
    _serialItem.hidden = YES;
    _viewItem.hidden = _viewSeparator == nil;
    NSMenuItem *fontSeparator = NSMenuItem.separatorItem;
    [viewItem.submenu insertItem:fontSeparator atIndex:2];
    NSMenuItem *font = [viewItem.submenu insertItemWithTitle:@"Console Font…"
        action:@selector(showConsoleFont:) keyEquivalent:@"" atIndex:3];
    NSMenuItem *larger = [viewItem.submenu insertItemWithTitle:@"Larger Text"
        action:@selector(largerText:) keyEquivalent:@"" atIndex:4];
    NSMenuItem *smaller = [viewItem.submenu insertItemWithTitle:@"Smaller Text"
        action:@selector(smallerText:) keyEquivalent:@"" atIndex:5];
    NSMenuItem *resetFont = [viewItem.submenu insertItemWithTitle:@"Default Console Font"
        action:@selector(resetConsoleFont:) keyEquivalent:@"" atIndex:6];
    _consoleFontItems = @[fontSeparator, font, larger, smaller, resetFont];
    for (NSMenuItem *item in _consoleFontItems) item.hidden = YES;
    _mediaItem = [[NSMenuItem alloc] initWithTitle:@"Media" action:NULL keyEquivalent:@""];
    _mediaItem.submenu = [[NSMenu alloc] initWithTitle:@"Media"];
    [menu addItem:_mediaItem];
    _mediaItem.hidden = YES;
    return self;
}
- (void)dealloc {
    [NSNotificationCenter.defaultCenter removeObserver:self];
    [self.terminal endFontSelection];
}
- (void)consoleWindowWillClose:(NSNotification *)notification {
    (void)notification;
    // AppKit may retain views until its next event-pool drain. Close the shared
    // panel at the window boundary, without depending on that deferred release.
    [self.terminal endFontSelection];
}
- (void)addAction:(int32_t)action title:(NSString *)title to:(NSMenu *)menu {
    if (!(self.visible & action_bit(action))) return;
    NSMenuItem *item = [menu addItemWithTitle:title action:@selector(performAction:) keyEquivalent:@""];
    item.tag = action;
    item.target = self;
}
- (void)addStatus:(int32_t)action to:(NSMenu *)menu {
    NSString *label = self.status[@(action)];
    if (!label.length) return;
    [menu addItemWithTitle:label action:NULL keyEquivalent:@""].enabled = NO;
}
- (void)updateMenus {
    for (NSMenuItem *item in self.consoleFontItems) {
        item.hidden = !self.serialActive;
        item.target = self.terminal;
        // Remove inactive equivalents explicitly: even a consumed-but-unhandled
        // menu lookup must not take Command +/- away from the graphical guest.
        if (item.action == @selector(largerText:)) item.keyEquivalent = self.serialActive ? @"+" : @"";
        if (item.action == @selector(smallerText:)) item.keyEquivalent = self.serialActive ? @"-" : @"";
    }
    NSMenu *media = self.mediaItem.submenu;
    [media removeAllItems];
    if (self.visible & action_bit(SK_WINDOW_DVD_INSERT)) {
        NSString *title = self.installer ? @"Installer ISO" : @"DVD";
        NSMenuItem *item = [media addItemWithTitle:title action:NULL keyEquivalent:@""];
        item.submenu = [[NSMenu alloc] initWithTitle:title];
        [self addStatus:SK_WINDOW_DVD_INSERT to:item.submenu];
        BOOL replacing = (self.visible & action_bit(SK_WINDOW_DVD_REPLACE)) != 0;
        [self addAction:replacing ? SK_WINDOW_DVD_REPLACE : SK_WINDOW_DVD_INSERT
                  title:replacing ? @"Replace ISO…" : @"Insert ISO…" to:item.submenu];
        if (self.visible & action_bit(SK_WINDOW_DVD_FOLDER))
            [self addAction:SK_WINDOW_DVD_FOLDER title:@"Insert Folder…" to:item.submenu];
        if (self.visible & action_bit(SK_WINDOW_DVD_REPLACE_FOLDER))
            [self addAction:SK_WINDOW_DVD_REPLACE_FOLDER title:@"Replace Folder…" to:item.submenu];
        if (self.visible & action_bit(SK_WINDOW_DVD_CANCEL))
            [self addAction:SK_WINDOW_DVD_CANCEL title:@"Cancel Preparation" to:item.submenu];
        [self addAction:SK_WINDOW_DVD_EJECT title:@"Eject" to:item.submenu];
    }
    if (self.visible & action_bit(SK_WINDOW_USB_READ_ONLY)) {
        NSMenuItem *item = [media addItemWithTitle:@"USB Disk" action:NULL keyEquivalent:@""];
        item.submenu = [[NSMenu alloc] initWithTitle:item.title];
        [self addStatus:SK_WINDOW_USB_READ_ONLY to:item.submenu];
        [self addAction:SK_WINDOW_USB_READ_ONLY title:@"Attach Read-Only Image…" to:item.submenu];
        [self addAction:SK_WINDOW_USB_TEMPORARY title:@"Attach Temporary-Writes Image…" to:item.submenu];
        [self addAction:SK_WINDOW_USB_WRITABLE title:@"Attach Writable Image…" to:item.submenu];
        [self addAction:SK_WINDOW_USB_EJECT title:@"Eject" to:item.submenu];
    }
    self.mediaItem.hidden = media.numberOfItems == 0;
    NSMenu *edit = self.editItem.submenu;
    [edit removeAllItems];
    if (self.clipboard) {
        for (NSMenuItem *item in self.clipboardItems) [edit addItem:item];
    }
    if (self.serialActive) {
        [edit addItemWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@""].target = self.terminal;
        [edit addItemWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@""].target = self.terminal;
    }
    [self addAction:SK_WINDOW_FILE_SEND title:@"Send File to Guest…" to:edit];
    [self addAction:SK_WINDOW_FILE_PASTE title:@"Paste Host File to Guest…" to:edit];
    [self addAction:SK_WINDOW_FILE_SAVE title:@"Save File from Guest…" to:edit];
    [self addStatus:SK_WINDOW_FILE_CANCEL to:edit];
    [self addAction:SK_WINDOW_FILE_CANCEL title:@"Cancel File Transfer" to:edit];
    self.editItem.hidden = edit.numberOfItems == 0;
}
- (void)configureVisible:(uint32_t)visible enabled:(uint32_t)enabled generation:(uint64_t)generation
               clipboard:(BOOL)clipboard installer:(BOOL)installer {
    self.viewItem.hidden = NO;
    self.viewSeparator.hidden = NO;
    self.displayItem.hidden = NO;
    self.serialItem.hidden = NO;
    if (self.generation != generation) {
        [self.actions removeAllObjects];
        [self.terminal.input setLength:0];
    }
    BOOL rebuild = self.visible != visible || self.clipboard != clipboard || self.installer != installer;
    self.visible = visible;
    self.enabled = enabled;
    self.clipboard = clipboard;
    self.installer = installer;
    self.generation = generation;
    if (rebuild) [self updateMenus];
}
- (BOOL)validateMenuItem:(NSMenuItem *)item {
    if (item.action != @selector(performAction:)) return YES;
    return !self.sheetOpen && (self.enabled & action_bit((int32_t)item.tag)) != 0;
}
- (void)enqueue:(int32_t)action host:(NSData *)host guest:(NSData *)guest generation:(uint64_t)generation {
    if (generation != self.generation || !(self.enabled & action_bit(action))) return;
    if (self.actions.count == actionCapacity || host.length >= pathCapacity || guest.length >= pathCapacity) {
        [self report:@"The selected path or action exceeds the VM window limit." action:action alert:YES];
        return;
    }
    SKWindowAction *item = [SKWindowAction new];
    item.kind = action;
    item.host = host;
    item.guest = guest;
    [self.actions addObject:item];
}
- (void)report:(NSString *)label action:(int32_t)action alert:(BOOL)alert {
    if (![self.status[@(action)] isEqualToString:label]) {
        self.status[@(action)] = label;
        [self updateMenus];
    }
    if (alert && !self.sheetOpen && self.window.isVisible) {
        NSAlert *message = [NSAlert new];
        message.messageText = label;
        self.sheetOpen = YES;
        __weak SKWindowControls *weakSelf = self;
        [message beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
            (void)response;
            weakSelf.sheetOpen = NO;
        }];
    }
}
- (void)chooseFile:(int32_t)action generation:(uint64_t)generation {
    NSOpenPanel *panel = [NSOpenPanel openPanel];
    BOOL folder = action == SK_WINDOW_DVD_FOLDER || action == SK_WINDOW_DVD_REPLACE_FOLDER;
    panel.canChooseDirectories = folder;
    panel.canChooseFiles = !folder;
    panel.allowsMultipleSelection = NO;
    panel.message = folder ? @"Choose a folder to insert as a read-only data CD." :
        (action == SK_WINDOW_DVD_INSERT || action == SK_WINDOW_DVD_REPLACE) ? @"Choose an ISO image." : @"Choose a file.";
    self.sheetOpen = YES;
    __weak SKWindowControls *weakSelf = self;
    [panel beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
        SKWindowControls *owner = weakSelf;
        owner.sheetOpen = NO;
        [panel orderOut:nil];
        if (response != NSModalResponseOK || owner.generation != generation) return;
        NSData *path = host_path(panel.URL);
        if (!path.length) return;
        if (action == SK_WINDOW_FILE_SEND) [owner guestPath:action host:path generation:generation];
        else [owner enqueue:action host:path guest:nil generation:generation];
    }];
}
- (void)guestPath:(int32_t)action host:(NSData *)host generation:(uint64_t)generation {
    BOOL download = action == SK_WINDOW_FILE_SAVE;
    NSAlert *dialog = [NSAlert new];
    dialog.messageText = download ? @"Guest source path" : @"Guest destination path";
    dialog.informativeText = download ? @"Enter an absolute path inside the guest." :
        @"Enter an absolute path inside the guest. Sending replaces any existing file at that path.";
    [dialog addButtonWithTitle:download ? @"Choose Save Location…" : @"Send File"];
    [dialog addButtonWithTitle:@"Cancel"];
    NSTextField *field = [[NSTextField alloc] initWithFrame:NSMakeRect(0, 0, 370, 24)];
    dialog.accessoryView = field;
    dialog.window.initialFirstResponder = field;
    self.sheetOpen = YES;
    __weak SKWindowControls *weakSelf = self;
    [dialog beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
        SKWindowControls *owner = weakSelf;
        owner.sheetOpen = NO;
        if (response != NSAlertFirstButtonReturn || owner.generation != generation) return;
        NSData *path = [field.stringValue dataUsingEncoding:NSUTF8StringEncoding];
        if (download) [owner chooseSave:path generation:generation];
        else [owner enqueue:action host:host guest:path generation:generation];
    }];
}
- (void)chooseSave:(NSData *)guest generation:(uint64_t)generation {
    NSSavePanel *panel = [NSSavePanel savePanel];
    panel.message = @"Choose a new host file. Existing files are kept.";
    panel.delegate = self;
    self.sheetOpen = YES;
    __weak SKWindowControls *weakSelf = self;
    [panel beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
        SKWindowControls *owner = weakSelf;
        owner.sheetOpen = NO;
        if (response == NSModalResponseOK)
            [owner enqueue:SK_WINDOW_FILE_SAVE host:host_path(panel.URL) guest:guest generation:generation];
    }];
}
- (BOOL)panel:(id)sender validateURL:(NSURL *)url error:(NSError **)error {
    (void)sender;
    if (![NSFileManager.defaultManager fileExistsAtPath:url.path]) return YES;
    if (error) *error = [NSError errorWithDomain:NSCocoaErrorDomain code:NSFileWriteFileExistsError
        userInfo:@{NSLocalizedDescriptionKey: @"Choose a new host path. The existing file will be kept."}];
    return NO;
}
- (void)performAction:(NSMenuItem *)item {
    if (![self validateMenuItem:item]) return;
    int32_t action = (int32_t)item.tag;
    uint64_t generation = self.generation;
    switch (action) {
        case SK_WINDOW_FILE_PASTE: {
            NSPasteboard *board = self.filePasteboard ?: NSPasteboard.generalPasteboard;
            NSArray<NSURL *> *urls = [board readObjectsForClasses:@[NSURL.class]
                options:@{NSPasteboardURLReadingFileURLsOnlyKey: @YES}];
            NSData *path = urls.count == 1 ? host_path(urls.firstObject) : nil;
            if (path.length) [self guestPath:action host:path generation:generation];
            else [self report:@"Copy one local file in Finder first." action:SK_WINDOW_FILE_CANCEL alert:YES];
            break;
        }
        case SK_WINDOW_FILE_SAVE: [self guestPath:action host:nil generation:generation]; break;
        case SK_WINDOW_DVD_EJECT:
        case SK_WINDOW_USB_EJECT: {
            if ((action == SK_WINDOW_DVD_EJECT && !self.installer)) {
                [self enqueue:action host:nil guest:nil generation:generation];
                break;
            }
            NSAlert *confirm = [NSAlert new];
            confirm.messageText = @"Eject the selected image?";
            confirm.informativeText = @"Unmount the image inside the guest before ejecting.";
            [confirm addButtonWithTitle:@"Cancel"];
            [confirm addButtonWithTitle:@"Eject"];
            self.sheetOpen = YES;
            __weak SKWindowControls *weakSelf = self;
            [confirm beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse response) {
                SKWindowControls *owner = weakSelf;
                owner.sheetOpen = NO;
                if (response == NSAlertSecondButtonReturn)
                    [owner enqueue:action host:nil guest:nil generation:generation];
            }];
            break;
        }
        case SK_WINDOW_DVD_CANCEL:
        case SK_WINDOW_FILE_CANCEL: [self enqueue:action host:nil guest:nil generation:generation]; break;
        default: [self chooseFile:action generation:generation]; break;
    }
}
- (void)showDisplay:(id)sender { (void)sender; [self showSerialPane:NO]; }
- (void)showSerial:(id)sender { (void)sender; [self showSerialPane:YES]; }
- (void)enterConsoleGeometry {
    NSWindow *window = self.window;
    if (window.styleMask & NSWindowStyleMaskFullScreen) return;
    self.consoleGeometry = YES;
    self.graphicsFrame = window.frame;
    self.graphicsStyle = window.styleMask;
    self.graphicsCollection = window.collectionBehavior;
    self.graphicsMin = window.contentMinSize;
    self.graphicsMax = window.contentMaxSize;
    self.graphicsAutosave = window.frameAutosaveName;
    if (self.graphicsAutosave.length) [window setFrameAutosaveName:@""];
    window.contentMinSize = NSZeroSize;
    window.contentMaxSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
    NSScreen *screen = window.screen ?: NSScreen.mainScreen;
    NSRect available = screen.visibleFrame;
    NSSize size = [NSScrollView frameSizeForContentSize:[self.terminal gridSize]
        horizontalScrollerClass:self.scroll.horizontalScroller.class
        verticalScrollerClass:self.scroll.verticalScroller.class borderType:self.scroll.borderType
        controlSize:NSControlSizeRegular scrollerStyle:self.scroll.scrollerStyle];
    if (!NSIsEmptyRect(available)) {
        NSRect content = [window contentRectForFrameRect:available];
        size.width = MIN(size.width, NSWidth(content));
        size.height = MIN(size.height, NSHeight(content));
    }
    NSRect frame = [window frameRectForContentRect:(NSRect){NSZeroPoint, size}];
    frame.origin = NSMakePoint(NSMinX(self.graphicsFrame), NSMaxY(self.graphicsFrame) - NSHeight(frame));
    if (!NSIsEmptyRect(available)) {
        frame.origin.x = MAX(NSMinX(available), MIN(NSMaxX(available) - NSWidth(frame), frame.origin.x));
        frame.origin.y = MAX(NSMinY(available), MIN(NSMaxY(available) - NSHeight(frame), frame.origin.y));
    }
    window.styleMask |= NSWindowStyleMaskResizable;
    window.collectionBehavior = NSWindowCollectionBehaviorFullScreenNone;
    [window setFrame:frame display:YES];
}
- (void)restoreGraphicsGeometry {
    if (!self.consoleGeometry) return;
    NSWindow *window = self.window;
    window.styleMask = self.graphicsStyle;
    window.collectionBehavior = self.graphicsCollection;
    window.contentMinSize = self.graphicsMin;
    window.contentMaxSize = self.graphicsMax;
    [window setFrame:self.graphicsFrame display:YES];
    if (self.graphicsAutosave.length) [window setFrameAutosaveName:self.graphicsAutosave];
    self.consoleGeometry = NO;
}
- (void)showSerialPane:(BOOL)serial {
    if (self.serialItem.hidden || self.serialActive == serial || self.sheetOpen) return;
    if (self.before) self.before();
    self.serialRevision += 1;
    if (serial) self.serialActive = YES;
    [self.terminal.input setLength:0];
    if (serial && !self.terminal) {
        self.scroll = [[NSScrollView alloc] initWithFrame:self.window.contentView.bounds];
        self.scroll.hasVerticalScroller = YES;
        self.scroll.hasHorizontalScroller = YES;
        self.terminal = [[SKSerialText alloc] initWithFrame:self.scroll.contentView.bounds];
        self.terminal.input = [NSMutableData data];
        self.terminal.editable = NO;
        self.terminal.selectable = YES;
        self.terminal.richText = YES;
        self.terminal.autoresizingMask = NSViewWidthSizable;
        self.terminal.verticallyResizable = YES;
        self.terminal.horizontallyResizable = YES;
        self.terminal.minSize = NSZeroSize;
        self.terminal.maxSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
        self.terminal.textContainer.widthTracksTextView = NO;
        self.terminal.textContainer.containerSize = NSMakeSize(CGFLOAT_MAX, CGFLOAT_MAX);
        self.terminal.textContainerInset = NSMakeSize(consoleTextInset, consoleTextInset);
        self.terminal.backgroundColor = NSColor.blackColor;
        self.scroll.documentView = self.terminal;
        [self.terminal applyConsoleFont:saved_console_font()];
    }
    self.window.contentView = serial ? self.scroll : self.graphics;
    if (serial) [self enterConsoleGeometry];
    else {
        [self.terminal endFontSelection];
        [self restoreGraphicsGeometry];
        self.serialActive = NO;
    }
    [self.window makeFirstResponder:serial ? self.terminal : self.focus];
    self.displayItem.state = serial ? NSControlStateValueOff : NSControlStateValueOn;
    self.serialItem.state = serial ? NSControlStateValueOn : NSControlStateValueOff;
    [self updateMenus];
    if (self.after) self.after();
}
@end

static SKWindowControls *owner(void *context) { return (__bridge SKWindowControls *)context; }
int32_t sk_window_has_action(void *controls) { return owner(controls).actions.count != 0; }
void sk_window_configure(void *controls, uint32_t visible, uint32_t enabled, uint64_t generation,
                         int32_t clipboard, int32_t installer) {
    [owner(controls) configureVisible:visible enabled:enabled generation:generation clipboard:clipboard != 0 installer:installer != 0];
}
int32_t sk_window_action(void *controls, uint8_t *host, uint8_t *guest, int32_t capacity,
                         int32_t *host_count, int32_t *guest_count) {
    SKWindowControls *window = owner(controls);
    SKWindowAction *item = window.actions.firstObject;
    if (!item || capacity <= 0) return 0;
    [window.actions removeObjectAtIndex:0];
    if (item.host.length > (NSUInteger)capacity || item.guest.length > (NSUInteger)capacity) return 0;
    *host_count = (int32_t)item.host.length;
    *guest_count = (int32_t)item.guest.length;
    if (*host_count) memcpy(host, item.host.bytes, (size_t)*host_count);
    if (*guest_count) memcpy(guest, item.guest.bytes, (size_t)*guest_count);
    return item.kind;
}
void sk_window_status(void *controls, int32_t action, const uint8_t *text, int32_t count, int32_t alert) {
    [owner(controls) report:utf8(text, count) ?: @"Invalid status text" action:action alert:alert != 0];
}
int32_t sk_window_serial_active(void *controls) { return owner(controls).serialActive; }
uint64_t sk_window_serial_revision(void *controls) { return owner(controls).serialRevision; }
void sk_window_serial_render(void *controls, const uint8_t *bytes, int32_t count,
                             const uint8_t *colors, int32_t color_count) {
    SKWindowControls *window = owner(controls);
    SKSerialText *view = window.terminal;
    NSString *line = utf8(bytes, count);
    if (!window.serialActive || !line || !view) return;
    NSArray<NSColor *> *palette = @[NSColor.whiteColor, NSColor.systemRedColor, NSColor.systemGreenColor,
        NSColor.systemYellowColor, NSColor.systemBlueColor, NSColor.systemPurpleColor, NSColor.systemCyanColor,
        NSColor.lightGrayColor, NSColor.darkGrayColor];
    NSTextStorage *storage = view.textStorage;
    NSRect visible = window.scroll.contentView.documentVisibleRect;
    BOOL follow = NSMaxY(visible) >= NSMaxY(view.bounds) - view.font.pointSize * 2;
    [storage beginEditing];
    [storage replaceCharactersInRange:NSMakeRange(0, storage.length) withString:line];
    NSMutableDictionary *attributes = [[view fontAttributes] mutableCopy];
    attributes[NSForegroundColorAttributeName] = palette[0];
    [storage setAttributes:attributes range:NSMakeRange(0, storage.length)];
    if (color_count > 0 && count >= color_count) {
        // One palette entry per UTF-8 scalar. AppKit ranges count UTF-16 units.
        NSUInteger start = 0;
        int32_t offset = 0;
        for (int32_t i = 0; i < color_count && offset < count;) {
            uint8_t color = colors[i];
            NSUInteger end = start;
            do {
                uint8_t byte = bytes[offset++];
                end += byte >= 0xf0 ? 2 : 1;
                while (offset < count && (bytes[offset] & 0xc0) == 0x80) ++offset;
                ++i;
            } while (i < color_count && offset < count && colors[i] == color);
            if (color && color < palette.count && end <= storage.length)
                [storage addAttribute:NSForegroundColorAttributeName value:palette[color] range:NSMakeRange(start, end - start)];
            start = end;
        }
    }
    [storage endEditing];
    if (follow) [view scrollRangeToVisible:NSMakeRange(storage.length, 0)];
}
int32_t sk_window_serial_input(void *controls, uint8_t *bytes, int32_t capacity) {
    SKWindowControls *window = owner(controls);
    NSMutableData *input = window.terminal.input;
    if (!window.serialActive || !input.length || capacity <= 0) return 0;
    NSUInteger count = MIN(input.length, (NSUInteger)capacity);
    memcpy(bytes, input.bytes, count);
    [input replaceBytesInRange:NSMakeRange(0, count) withBytes:NULL length:0];
    return (int32_t)count;
}

// Preboot controls only collect input and display worker progress. Snapshot
// preparation, cancellation policy and all filesystem operations live in Yugo.
int32_t sk_folder_choose(uint8_t *path, int32_t capacity, int32_t *device_kind) {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    NSOpenPanel *panel = [NSOpenPanel openPanel];
    panel.canChooseDirectories = YES;
    panel.canChooseFiles = NO;
    panel.allowsMultipleSelection = NO;
    panel.message = @"Choose one folder to present to the guest.";
    NSSegmentedControl *kind = [NSSegmentedControl segmentedControlWithLabels:@[@"Hard Disk", @"CD-ROM"]
        trackingMode:NSSegmentSwitchTrackingSelectOne target:nil action:NULL];
    kind.selectedSegment = *device_kind == 1 ? 1 : 0;
    panel.accessoryView = kind;
    [NSApp activateIgnoringOtherApps:YES];
    if ([panel runModal] != NSModalResponseOK) return 0;
    NSData *selected = host_path(panel.URL);
    if (!selected.length || selected.length > (NSUInteger)capacity) return -1;
    memcpy(path, selected.bytes, selected.length);
    *device_kind = kind.selectedSegment == 1 ? 1 : 0;
    return (int32_t)selected.length;
}

@interface SKFolderProgress : NSObject <NSWindowDelegate>
@property(nonatomic, strong) NSPanel *panel;
@property(nonatomic, strong) NSTextField *label;
@property(nonatomic, strong) NSProgressIndicator *bar;
@property(nonatomic) BOOL cancelled;
@end
@implementation SKFolderProgress
- (void)cancel:(id)sender { (void)sender; self.cancelled = YES; }
- (BOOL)windowShouldClose:(NSWindow *)sender { (void)sender; self.cancelled = YES; return NO; }
@end

void *sk_folder_progress_begin(void) {
    [NSApplication sharedApplication];
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    SKFolderProgress *progress = [SKFolderProgress new];
    progress.panel = [[NSPanel alloc] initWithContentRect:NSMakeRect(0, 0, 440, 130)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
        backing:NSBackingStoreBuffered defer:NO];
    progress.panel.title = @"Preparing Folder Media";
    progress.panel.delegate = progress;
    progress.label = [NSTextField labelWithString:@"Scanning folder…"];
    progress.label.frame = NSMakeRect(20, 88, 400, 22);
    progress.bar = [[NSProgressIndicator alloc] initWithFrame:NSMakeRect(20, 57, 400, 18)];
    progress.bar.style = NSProgressIndicatorStyleBar;
    progress.bar.indeterminate = YES;
    [progress.bar startAnimation:nil];
    NSButton *cancel = [NSButton buttonWithTitle:@"Cancel" target:progress action:@selector(cancel:)];
    cancel.frame = NSMakeRect(330, 12, 90, 28);
    [progress.panel.contentView addSubview:progress.label];
    [progress.panel.contentView addSubview:progress.bar];
    [progress.panel.contentView addSubview:cancel];
    [progress.panel center];
    [progress.panel makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
    return (__bridge_retained void *)progress;
}
int32_t sk_folder_progress_poll(void *context, const uint8_t *text, int32_t length,
                               uint64_t completed, uint64_t total) {
    SKFolderProgress *progress = (__bridge SKFolderProgress *)context;
    progress.label.stringValue = [[NSString alloc] initWithBytes:text length:(NSUInteger)length
        encoding:NSUTF8StringEncoding] ?: @"Preparing media";
    progress.bar.indeterminate = total == 0;
    if (total) {
        progress.bar.maxValue = (double)total;
        progress.bar.doubleValue = (double)completed;
    }
    // A bounded event pump keeps cancellation responsive without running any
    // filesystem work or monopolizing the launcher's progress loop.
    for (NSUInteger count = 0; count < 32; ++count) {
        NSEvent *event = [NSApp nextEventMatchingMask:NSEventMaskAny untilDate:NSDate.distantPast
            inMode:NSDefaultRunLoopMode dequeue:YES];
        if (!event) break;
        [NSApp sendEvent:event];
    }
    [NSApp updateWindows];
    return progress.cancelled ? 1 : 0;
}
void sk_folder_progress_end(void *context) {
    SKFolderProgress *progress = (__bridge_transfer SKFolderProgress *)context;
    progress.panel.delegate = nil;
    [progress.panel orderOut:nil];
    [progress.panel close];
}
