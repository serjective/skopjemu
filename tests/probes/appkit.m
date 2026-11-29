#import <AppKit/AppKit.h>
#include <stdio.h>
int main(void) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app finishLaunching];
        NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(100,100,500,220)
            styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable
            backing:NSBackingStoreBuffered defer:NO];
        [window setReleasedWhenClosed:NO];
        [window setTitle:@"Skopjemu — platform probe"];
        NSTextField *label = [NSTextField labelWithString:@"Skopjemu AppKit preflight"];
        [label setFrame:NSMakeRect(30,95,440,30)];
        [[window contentView] addSubview:label];
        [window makeKeyAndOrderFront:nil];
        NSDate *end = [NSDate dateWithTimeIntervalSinceNow:0.25];
        while ([end timeIntervalSinceNow] > 0) {
            NSEvent *event = [app nextEventMatchingMask:NSEventMaskAny untilDate:end
                inMode:NSDefaultRunLoopMode dequeue:YES];
            if (event) [app sendEvent:event];
            [app updateWindows];
        }
        printf("appkit window=%s\n", [window isVisible] ? "visible" : "not-visible");
        int result = [window isVisible] ? 0 : 1;
        [window close];
        return result;
    }
}
