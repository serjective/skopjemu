// Independent hardware-debug acceptance: exception delivery is performed by
// HVF/Arm hardware, not by Skopjemu synthesizing a successful register write.
.include "common.inc"
.equ MDSCR_MDE, (1 << 15)      // monitor debug enable
.equ MDSCR_KDE, (1 << 13)      // kernel debug enable
.equ MDSCR_SS, 1              // software step enable
.equ PSTATE_SS, (1 << 21)
.equ EL1H, 5
.equ DAIF_MASK, 0x3c0         // D,A,I,F: saved status bits 9..6
.equ BREAK_EL1, ((15 << 5) | (1 << 1) | 1) // BAS=all four instruction bytes, PMC=EL1, E
.equ BREAK_EL0, ((15 << 5) | (2 << 1) | 1) // PMC=EL0
.equ WATCH_WRITE_EL1, ((255 << 5) | (2 << 3) | (1 << 1) | 1) // eight bytes, LSC=store, PAC=EL1, E
.section .text.start,"ax"
.global _start
_start:
    uart_init
    adr x0, vectors
    msr vbar_el1, x0
    mov x20, #0               // completed exception count
    mov x0, #(MDSCR_MDE | MDSCR_KDE)
    msr mdscr_el1, x0
    mrs x1, mdscr_el1
    and x1, x1, x0
    cmp x1, x0
    b.ne fail

    mov x21, #0               // phase: EL1 hardware breakpoint
    adr x23, break_target
    msr dbgbvr0_el1, x23
    mov x0, #BREAK_EL1
    msr dbgbcr0_el1, x0
    isb
    msr daifclr, #8           // unmask debug exceptions (PSTATE.D)
    b break_target
break_target:
    nop                      // must trap before executing, then execute on retry
    cmp x20, #1
    b.ne fail

    mov x21, #1               // phase: EL1 write watchpoint
    adr x24, watched
    msr dbgwvr0_el1, x24
    mov x0, #WATCH_WRITE_EL1
    msr dbgwcr0_el1, x0
    isb
    adr x23, watch_target
watch_target:
    str xzr, [x24]
    cmp x20, #2
    b.ne fail

    mov x21, #2               // phase: single instruction step in EL1
    mov x0, #(MDSCR_MDE | MDSCR_KDE | MDSCR_SS)
    msr mdscr_el1, x0
    adr x0, step_target
    msr elr_el1, x0
    mov x0, #EL1H
    orr x0, x0, #PSTATE_SS
    msr spsr_el1, x0          // ERET arms stepping with D clear and SS set
    adr x23, after_step
    eret
step_target:
    nop
after_step:
    cmp x20, #3
    b.ne fail

    mov x21, #3               // phase: hardware breakpoint from EL0
    adr x23, user_target
    msr dbgbvr0_el1, x23
    mov x0, #BREAK_EL0
    msr dbgbcr0_el1, x0
    isb
    msr elr_el1, x23
    msr spsr_el1, xzr         // EL0t, debug unmasked
    eret
user_target:
    b fail                   // handler returns directly to the kernel continuation
after_user:
    cmp x20, #4
    b.ne fail
    mov x21, #4               // phase: EL0 cannot write MDSCR_EL1
    adr x23, user_denied
    msr elr_el1, x23
    msr spsr_el1, xzr
    eret
user_denied:
    msr mdscr_el1, xzr
    b fail
after_denied:
    cmp x20, #5
    b.ne fail
    // Exception entry itself must not silently clear the guest's control bank.
    mrs x0, mdscr_el1
    mov x1, #(MDSCR_MDE | MDSCR_KDE)
    and x0, x0, x1
    cmp x0, x1
    b.ne fail
    emit 68                  // D
    emit 10
    off
handler:
    mrs x0, esr_el1
    lsr x0, x0, #26          // ESR.EC
    mrs x1, elr_el1
    cmp x1, x23
    b.ne fail
    mrs x2, spsr_el1
    and x2, x2, #15          // saved execution mode, AArch64 only
    cmp x21, #3
    b.hs lower_el
    cmp x22, #0x200          // current EL using SP_EL1, synchronous vector
    b.ne fail
    cmp x2, #EL1H
    b.ne fail
    cbz x21, breakpoint
    cmp x21, #1
    b.eq watchpoint
    cmp x0, #0x33            // software step at current EL
    b.ne fail
    mov x0, #(MDSCR_MDE | MDSCR_KDE)
    msr mdscr_el1, x0        // stop stepping; SPSR.SS is already clear on this trap
    b return_same
breakpoint:
    cmp x0, #0x31            // hardware breakpoint at current EL
    b.ne fail
    msr dbgbcr0_el1, xzr     // disable and retry the same instruction
    b return_same
watchpoint:
    cmp x0, #0x35            // watchpoint at current EL
    b.ne fail
    mrs x0, far_el1
    cmp x0, x24
    b.ne fail
    mrs x0, esr_el1
    tbz x0, #6, fail         // ISS.WnR=1: store watchpoint
    msr dbgwcr0_el1, xzr
    add x1, x1, #4          // skip the observed store; don't assume memory commit timing
    msr elr_el1, x1
    b return_same
lower_el:
    cmp x22, #0x400          // lower EL AArch64 synchronous vector
    b.ne fail
    cbnz x2, fail            // saved EL0t
    cmp x21, #4
    b.eq denied
    cmp x0, #0x30            // hardware breakpoint from lower EL
    b.ne fail
    msr dbgbcr0_el1, xzr
    adr x1, after_user
    b return_kernel
denied:
    cbnz x0, fail            // privileged MDSCR write is UNDEFINED (EC=Unknown)
    adr x1, after_denied
return_kernel:
    msr elr_el1, x1
    mov x0, #(EL1H | DAIF_MASK)
    msr spsr_el1, x0
return_same:
    add x20, x20, #1
    isb
    eret
fail:
    emit 70                  // F, followed by the failing phase number
    add x0, x21, #48          // ASCII digit for phases 0..4
    str w0, [x10]
    emit 10
    off
.balign 2048
vectors:
    .rept 4
    b fail
    .balign 128
    .endr
    mov x22, #0x200          // EL1h synchronous
    b handler
    .balign 128
    .rept 3
    b fail
    .balign 128
    .endr
    mov x22, #0x400          // EL0 A64 synchronous
    b handler
    .balign 128
    .rept 7
    b fail
    .balign 128
    .endr
.section .data
.balign 8
watched:
    .quad 0
