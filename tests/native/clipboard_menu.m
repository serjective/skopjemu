#import <AppKit/AppKit.h>
#include <stdint.h>
#include <stdio.h>

void sk_clipboard_test_front(void) {
    [NSApp unhide:nil];
    [NSApp activateIgnoringOtherApps:YES];
    for (NSWindow *window in NSApp.windows) {
        [window makeKeyAndOrderFront:nil];
        [window orderFrontRegardless];
        fprintf(stderr, "CLIPBOARD_WINDOW visible=%d mini=%d hidden=%d screen=%d view_hidden=%d occlusion=%lu\n",
            window.isVisible, window.isMiniaturized, NSApp.hidden, window.screen != nil,
            window.contentView.isHiddenOrHasHiddenAncestor, (unsigned long)window.occlusionState);
    }
}

int32_t sk_clipboard_test_menu(int32_t action) {
    NSMenu *edit = [NSApp.mainMenu itemWithTitle:@"Edit"].submenu;
    NSString *title = action == 1 ? @"Copy from Guest" : @"Paste to Guest";
    NSMenuItem *item = [edit itemWithTitle:title];
    [edit update];
    if (!item || !item.enabled || (action != 1 && action != 2)) return 0;
    return [NSApp sendAction:item.action to:item.target from:item] ? 1 : 0;
}
void sk_clipboard_test_close(void) {
    [[NSPasteboard pasteboardWithName:@"SkopjemuPrivateClipboardAcceptance"] releaseGlobally];
}
