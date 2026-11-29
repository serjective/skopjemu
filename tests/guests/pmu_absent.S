// An absent PMU is a guest UNDEFINED exception, not successful zero counters.
// Check the independently encoded EL1h/EL1t/EL0t vector banks, saved PC/state,
// register side effects and ERET. Handlers use only GPRs and no stack storage.
.include "common.inc"
.equ ESR_UNKNOWN_A64, (1 << 25) // EC=0, IL=1, ISS=0
.equ EL1H, 5
.equ EL1T, 4
.equ EL0T, 0
.section .text.start,"ax"
.global _start
_start:
    uart_init
    adr x0, vectors
    msr vbar_el1, x0
    isb
    mov x20, #0               // completed exception count
    mov x21, #EL1H            // expected saved mode
    mov x24, #0x200           // current EL using SP_EL1, synchronous slot
    adr x22, read_control
    mov x0, #123              // faulting MRS must preserve its destination
read_control:
    mrs x0, pmcr_el0
    cmp x0, #123
    b.ne fail
    adr x22, write_control
write_control:
    msr pmcr_el0, xzr
    adr x22, read_cycles
read_cycles:
    mrs xzr, pmccntr_el0      // even an XZR destination must fault
    mov x21, #EL1T
    mov x24, #0               // current EL using SP_EL0
    msr spsel, #0
    adr x22, read_thread
read_thread:
    mrs x0, pmcr_el0
    msr spsel, #1
    mov x21, #EL0T
    mov x24, #0x400           // lower EL, AArch64 synchronous slot
    adr x22, read_user
    msr elr_el1, x22
    msr spsr_el1, xzr
    eret
read_user:
    mrs x0, pmcr_el0
    // The final handler returns here in EL1h after verifying the EL0 context.
    cmp x20, #5
    b.ne fail
    emit 85                   // ASCII U: five correct undefined exceptions
    emit 10
    off
fail:
    emit 70                   // ASCII F
    off
.balign 2048                  // VBAR alignment, 16 slots of128 bytes
vectors:
    mov x23, #0
    b synchronous
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    mov x23, #0x200
    b synchronous
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    mov x23, #0x400
    b synchronous
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
    b fail
.balign 128
synchronous:
    cmp x23, x24
    b.ne fail
    mrs x1, esr_el1
    mov x2, #ESR_UNKNOWN_A64
    cmp x1, x2
    b.ne fail
    mrs x1, elr_el1
    cmp x1, x22
    b.ne fail
    mrs x2, spsr_el1
    and x2, x2, #31           // saved M[4:0], including nRW
    cmp x2, x21
    b.ne fail
    add x20, x20, #1
    add x1, x1, #4           // deliberate recovery skips the undefined MRS/MSR
    msr elr_el1, x1
    cbnz x21, return
    mov x2, #EL1H
    msr spsr_el1, x2          // final EL0 fixture recovers directly to EL1h
return:
    eret
