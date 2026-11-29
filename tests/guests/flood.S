 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 uart_init
 mov w0, #70
loop:
 strb w0, [x10]
 b loop
