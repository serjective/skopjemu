 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 mov x20, x0
 uart_init
 // FDT totalsize is a big-endian u32 at byte offset 4.
 ldrb w21, [x20, #4]
 lsl w21, w21, #8
 ldrb w2, [x20, #5]
 orr w21, w21, w2
 lsl w21, w21, #8
 ldrb w2, [x20, #6]
 orr w21, w21, w2
 lsl w21, w21, #8
 ldrb w2, [x20, #7]
 orr w21, w21, w2
loop:
 ldrb w0, [x20], #1
 strb w0, [x10]
 subs w21, w21, #1
 b.ne loop
 off
