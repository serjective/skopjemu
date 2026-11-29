// Preserve the source colour space and round samples to 8 bits only once.
// A 100-pixel margin on the 1024-pixel canvas matches macOS Dock icon sizing.
#import <Foundation/Foundation.h>
#import <ImageIO/ImageIO.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <math.h>

enum {
    canvas_pixels = 1024, // the largest macOS icon size: 512 points at 2x
    body_pixels = 824, // Apple's icon-body square on that canvas
    margin_pixels = (canvas_pixels - body_pixels) / 2, // 100 on every side
    rgba_components = 4,
    output_bits_per_component = 8,
};

// Round a straight (unpremultiplied) sample in 0...1 to the nearest 8-bit value.
static uint8_t nearest_byte(float value) {
    return (uint8_t)lrintf(fminf(fmaxf(value, 0.0f), 1.0f) * 255.0f);
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 3) {
            fprintf(stderr, "usage: inset_icon ARTWORK.png OUTPUT.png\n");
            return 2;
        }
        NSURL *sourceURL = [NSURL fileURLWithPath:@(argv[1])];
        CGImageSourceRef source = CGImageSourceCreateWithURL((__bridge CFURLRef)sourceURL, NULL);
        CGImageRef artwork = source ? CGImageSourceCreateImageAtIndex(source, 0, NULL) : NULL;
        if (source) CFRelease(source);
        if (!artwork) {
            fprintf(stderr, "cannot decode %s\n", argv[1]);
            return 1;
        }
        // Scaling a non-square image into the square body would distort it.
        if (CGImageGetWidth(artwork) != CGImageGetHeight(artwork)) {
            fprintf(stderr, "artwork must be square, not %zux%zu\n", CGImageGetWidth(artwork), CGImageGetHeight(artwork));
            CGImageRelease(artwork);
            return 1;
        }
        // The artwork's own colour space (Display P3 for the current source),
        // so drawing resamples without converting colours.
        CGColorSpaceRef space = CGImageGetColorSpace(artwork);
        size_t pixel_count = (size_t)canvas_pixels * canvas_pixels;

        // Resampling must blend premultiplied colour, or transparent edge
        // pixels bleed their hidden colour. Float components keep full
        // precision until the single rounding below.
        float *premultiplied = calloc(pixel_count * rgba_components, sizeof(float));
        CGContextRef context = CGBitmapContextCreate(premultiplied, canvas_pixels, canvas_pixels, 32,
            canvas_pixels * rgba_components * sizeof(float), space,
            kCGImageAlphaPremultipliedLast | kCGBitmapFloatComponents | kCGBitmapByteOrder32Host);
        if (!context) {
            fprintf(stderr, "cannot create a float RGBA context in the artwork's colour space\n");
            CGImageRelease(artwork);
            free(premultiplied);
            return 1;
        }
        CGContextSetInterpolationQuality(context, kCGInterpolationHigh);
        // Everything outside this rectangle stays fully transparent (calloc).
        CGRect body = CGRectMake(margin_pixels, margin_pixels, body_pixels, body_pixels);
        CGContextDrawImage(context, body, artwork);
        CGContextRelease(context);

        // PNG stores straight alpha: divide colour by coverage, then round.
        uint8_t *straight = malloc(pixel_count * rgba_components);
        for (size_t pixel = 0; pixel < pixel_count; pixel++) {
            const float *input = premultiplied + pixel * rgba_components;
            uint8_t *output = straight + pixel * rgba_components;
            float alpha = fminf(fmaxf(input[3], 0.0f), 1.0f);
            output[3] = nearest_byte(alpha);
            for (int channel = 0; channel < 3; channel++) {
                // A fully transparent pixel has no colour; store zero.
                output[channel] = output[3] == 0 ? 0 : nearest_byte(input[channel] / alpha);
            }
        }
        free(premultiplied);

        CGDataProviderRef provider = CGDataProviderCreateWithData(NULL, straight, pixel_count * rgba_components, NULL);
        CGImageRef icon = CGImageCreate(canvas_pixels, canvas_pixels, output_bits_per_component,
            output_bits_per_component * rgba_components, canvas_pixels * rgba_components, space,
            kCGImageAlphaLast | kCGBitmapByteOrderDefault, provider, NULL, false, kCGRenderingIntentDefault);
        CGDataProviderRelease(provider);
        NSURL *outputURL = [NSURL fileURLWithPath:@(argv[2])];
        CGImageDestinationRef destination = CGImageDestinationCreateWithURL((__bridge CFURLRef)outputURL,
            (__bridge CFStringRef)UTTypePNG.identifier, 1, NULL);
        BOOL written = NO;
        if (destination && icon) {
            CGImageDestinationAddImage(destination, icon, NULL);
            written = CGImageDestinationFinalize(destination);
        }
        if (destination) CFRelease(destination);
        CGImageRelease(icon);
        CGImageRelease(artwork); // last: space is borrowed from the artwork
        free(straight);
        if (!written) {
            fprintf(stderr, "cannot write %s\n", argv[2]);
            return 1;
        }
    }
    return 0;
}
