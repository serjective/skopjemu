.include "common.inc"
.section .text.start,"ax"
.global _start
_start:
    // GICD_TYPER2(+12) is readable; +16 is unsupported. The second failure
    // must leave PC at this LDP and never reach the following serial side effect.
    mov x11, #0x08000000
    add x11, x11, #12
faulting_pair:
    ldp w1, w2, [x11], #8
    uart_init
    emit 88 // X must never be transmitted
    off
