// Stage-2-trapped MMIO must not bypass a guest's active watchpoint silently.
// The initial debug profile rejects the access before this UART side effect.
.include "common.inc"
.equ MDSCR_MONITORS, ((1 << 15) | (1 << 13)) // MDE | KDE
.equ WATCH_UART, ((1 << 5) | (2 << 3) | (1 << 1) | 1) // byte0, store, EL1, E
.section .text.start,"ax"
.global _start
_start:
    uart_init
    msr dbgwvr0_el1, x10
    mov x0, #WATCH_UART
    msr dbgwcr0_el1, x0
    mov x0, #MDSCR_MONITORS
    msr mdscr_el1, x0
    isb
    msr daifclr, #8          // unmask current-EL debug exceptions
    mov w5, #88              // ASCII X must never reach the device
    strb w5, [x10]
    b .
