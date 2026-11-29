 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 // FDT magic is big endian d0 0d fe ed; this LE load sees 0xedfe0dd0.
 ldr w2, [x0]
 mov w3, #0x0dd0
 movk w3, #0xedfe, lsl #16
 cmp w2, w3
 b.ne fail
 uart_init
 // Distinct nibbles in 0xfedcba9876543210 expose width/byte-order errors.
 mov x2, #0x3210
 movk x2, #0x7654, lsl #16
 movk x2, #0xba98, lsl #32
 movk x2, #0xfedc, lsl #48
 mov x3, #0x40100000 // scratch RAM above the image and DTB
 str x2, [x3]
 ldr x4, [x3]
 cmp x2, x4
 b.ne fail
 mov w4, #-1
 adds w4, w4, #1
 b.ne fail
 b.cc fail
 adr x11, message
loop:
 ldrb w0, [x11], #1
 cbz w0, done
 strb w0, [x10]
 b loop
done:
 off
fail:
 uart_init
 emit 70
 off
message: .asciz "Skopje 67\n"
