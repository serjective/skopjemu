// EDK II accepts bottom-up, DWORD-aligned BGR rows in a BI_RGB BMP.
#import <Foundation/Foundation.h>
#import <ImageIO/ImageIO.h>
#include <math.h>

enum {
    bitmapFileHeaderBytes = 14,
    bitmapInfoHeaderBytes = 40,
    bitmapPixelOffset = bitmapFileHeaderBytes + bitmapInfoHeaderBytes,
    rgbaBytesPerPixel = 4,
    bgrBytesPerPixel = 3,
    bitsPerComponent = 8,
    // Match the emulator's per-axis framebuffer bound; also bounds allocations.
    maximumImageDimension = 3072,
};

static void writeLE16(uint8_t *destination, uint16_t value) {
    destination[0] = value;
    destination[1] = value >> 8;
}

static void writeLE32(uint8_t *destination, uint32_t value) {
    for (unsigned byte = 0; byte < sizeof(value); ++byte) {
        destination[byte] = value >> (byte * bitsPerComponent);
    }
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 5) {
            fprintf(stderr, "usage: uefi-logo SOURCE.png OUTPUT.bmp MAX_WIDTH MAX_HEIGHT\n");
            return 2;
        }
        int maximumWidth = [@(argv[3]) intValue];
        int maximumHeight = [@(argv[4]) intValue];
        if (maximumWidth <= 0 || maximumHeight <= 0 ||
            maximumWidth > maximumImageDimension || maximumHeight > maximumImageDimension) {
            fprintf(stderr, "invalid logo bounds\n");
            return 2;
        }
        NSURL *sourceURL = [NSURL fileURLWithPath:@(argv[1])];
        CGImageSourceRef source = CGImageSourceCreateWithURL((__bridge CFURLRef)sourceURL, NULL);
        CGImageRef image = source ? CGImageSourceCreateImageAtIndex(source, 0, NULL) : NULL;
        if (source) CFRelease(source);
        if (!image) {
            fprintf(stderr, "cannot decode %s\n", argv[1]);
            return 1;
        }
        size_t sourceWidth = CGImageGetWidth(image);
        size_t sourceHeight = CGImageGetHeight(image);
        // Preserve aspect ratio, only reducing artwork that exceeds the bounds.
        double scale = fmin(1.0, fmin((double)maximumWidth / sourceWidth,
                                     (double)maximumHeight / sourceHeight));
        size_t width = MAX(1, (size_t)floor(sourceWidth * scale));
        size_t height = MAX(1, (size_t)floor(sourceHeight * scale));
        size_t rgbaStride = width * rgbaBytesPerPixel;
        uint8_t *rgba = calloc(height, rgbaStride);
        CGColorSpaceRef space = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
        CGContextRef context = rgba && space ? CGBitmapContextCreate(rgba, width, height,
            bitsPerComponent, rgbaStride, space,
            kCGImageAlphaPremultipliedLast | kCGBitmapByteOrder32Big) : NULL;
        if (space) CGColorSpaceRelease(space);
        if (!context) {
            fprintf(stderr, "cannot allocate the logo bitmap\n");
            CGImageRelease(image);
            free(rgba);
            return 1;
        }
        // BMP/HII has no alpha. Draw onto opaque black to match the boot screen,
        // including antialiased edges, rather than discarding PNG transparency.
        CGContextSetRGBFillColor(context, 0, 0, 0, 1);
        CGContextFillRect(context, CGRectMake(0, 0, width, height));
        CGContextSetInterpolationQuality(context, kCGInterpolationHigh);
        CGContextDrawImage(context, CGRectMake(0, 0, width, height), image);
        CGContextRelease(context);
        CGImageRelease(image);

        size_t bgrStride = (width * bgrBytesPerPixel + 3) & ~(size_t)3;
        size_t pixelBytes = bgrStride * height;
        NSMutableData *bitmap = [NSMutableData dataWithLength:bitmapPixelOffset + pixelBytes];
        uint8_t *bytes = bitmap.mutableBytes;
        bytes[0] = 'B';
        bytes[1] = 'M';
        writeLE32(bytes + 2, (uint32_t)bitmap.length); // bfSize
        writeLE32(bytes + 10, bitmapPixelOffset); // bfOffBits
        writeLE32(bytes + 14, bitmapInfoHeaderBytes); // biSize
        writeLE32(bytes + 18, (uint32_t)width); // biWidth
        writeLE32(bytes + 22, (uint32_t)height); // positive biHeight: bottom-up
        writeLE16(bytes + 26, 1); // biPlanes must be one
        writeLE16(bytes + 28, bitsPerComponent * bgrBytesPerPixel); // biBitCount
        writeLE32(bytes + 34, (uint32_t)pixelBytes); // biSizeImage
        // Zero-initialized fields: reserved words, BI_RGB compression, unspecified
        // physical resolution and no palette (all colours are direct BGR).
        for (size_t row = 0; row < height; ++row) {
            const uint8_t *input = rgba + (height - 1 - row) * rgbaStride;
            uint8_t *output = bytes + bitmapPixelOffset + row * bgrStride;
            for (size_t column = 0; column < width; ++column) {
                output[0] = input[2];
                output[1] = input[1];
                output[2] = input[0];
                input += rgbaBytesPerPixel;
                output += bgrBytesPerPixel;
            }
        }
        free(rgba);
        NSError *error = nil;
        if (![bitmap writeToFile:@(argv[2]) options:NSDataWritingAtomic error:&error]) {
            fprintf(stderr, "cannot write logo: %s\n", error.localizedDescription.UTF8String);
            return 1;
        }
        printf("%zu %zu\n", width, height);
    }
    return 0;
}
