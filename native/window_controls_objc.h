#import <AppKit/AppKit.h>
#include "window_controls.h"

@interface SKWindowControls : NSObject
@property(nonatomic, readonly) BOOL serialActive;
// A named board lets acceptance tests exercise file paste without reading the
// user's general pasteboard. Production reads it only on explicit action.
@property(nonatomic, strong) NSPasteboard *filePasteboard;
- (instancetype)initWithWindow:(NSWindow *)window graphics:(NSView *)graphics
                         focus:(NSView *)focus menu:(NSMenu *)menu
                        before:(void (^)(void))before after:(void (^)(void))after;
@end
