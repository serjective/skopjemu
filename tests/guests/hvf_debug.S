// Linux's debug initialization must clear real HVF register storage. Verify
// that value registers retain writes independently of enabling debug exceptions.
.include "common.inc"
.section .text.start,"ax"
.global _start
_start:
    uart_init
    msr osdlr_el1, xzr
    msr oslar_el1, xzr
    mrs x0, oslsr_el1
    cbnz x0, fail
    msr dbgbcr0_el1, xzr
    mov x1, #0x1234             // arbitrary aligned breakpoint address, disabled
    msr dbgbvr0_el1, x1
    mrs x0, dbgbvr0_el1
    cmp x0, x1
    b.ne fail
    emit 68                    // ASCII D: debug storage retained the write
    off
fail:
    emit 70                    // ASCII F
    off
