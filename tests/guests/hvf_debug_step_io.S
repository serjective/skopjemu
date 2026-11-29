// A host-emulated instruction cannot silently disappear from single stepping.
// Until software-step completion is modeled, this store must be rejected before
// it sends X to the UART. Native instruction stepping has separate acceptance.
.include "common.inc"
.equ MDSCR_STEP, ((1 << 15) | (1 << 13) | 1) // MDE | KDE | SS
.equ PSTATE_SS, (1 << 21)
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov w5, #88              // ASCII X must never reach the device
    mov x0, #MDSCR_STEP
    msr mdscr_el1, x0
    adr x0, target
    msr elr_el1, x0
    mov x0, #5               // EL1h, D clear
    orr x0, x0, #PSTATE_SS
    msr spsr_el1, x0
    eret
target:
    strb w5, [x10]
    b .
