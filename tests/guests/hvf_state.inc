.include "common.inc"
.equ MDSCR_MONITORS, ((1 << 15) | (1 << 13)) // MDE | KDE
.equ CYCLE_BIT, (1 << 31)
.equ UART_FR, 0x18
.equ UART_RX_EMPTY, (1 << 4)
.equ PMU_INTID, 23           // banked PPI7, must reach only its owning CPU
.section .text.start,"ax"
.global _start
_start:
    uart_init
    bl fresh
    bl irq_setup
    msr daifclr, #2         // primary must not receive a secondary's PPI
    mov x19, #1              // logical CPU affinity, primary is zero
next_cpu:
    mov x20, #0              // two CPU_ON epochs per secondary
next_epoch:
    adr x21, done
    str xzr, [x21]
    mov x1, x19
    adr x2, secondary
    mov x3, #0
    mov w0, #3
    movk w0, #0xc400, lsl #16 // PSCI CPU_ON, SMC64
    smc #0
    cbnz x0, fail
wait_done:
    ldr x0, [x21]
    cbz x0, wait_done
    cmp x0, #1
    b.ne fail
wait_off:
    mov x1, x19
    mov x2, #0              // lowest affinity level
    mov w0, #4
    movk w0, #0xc400, lsl #16 // PSCI AFFINITY_INFO, SMC64
    smc #0
    cbz x0, wait_off         // ON=0; OFF=1
    cmp x0, #1
    b.ne fail
    bl fresh                // secondary writes have not affected the primary
    add x20, x20, #1
    cmp x20, #2
    b.lo next_epoch
    add x19, x19, #1
    cmp x19, #CPU_COUNT
    b.lo next_cpu
    // Also dirty the primary so host/guest whole-machine reset exercises it.
    msr daifset, #2         // retain an asserted level across the reset command
    bl dirty
    emit 83                 // S
    emit 10
input:
    ldr w0, [x10, #UART_FR]
    tst w0, #UART_RX_EMPTY
    b.ne input
    ldr w0, [x10]
    cmp w0, #114             // r: PSCI SYSTEM_RESET
    b.eq reset
    cmp w0, #113             // q: PSCI SYSTEM_OFF
    b.ne input
    off
reset:
    mov w0, #9
    movk w0, #0x8400, lsl #16
    smc #0
    b fail
secondary:
    bl fresh
    bl irq_setup
    bl dirty
    mov x28, #0            // this CPU's IRQ completion flag
    msr daifclr, #2
wait_own_irq:
    cbnz x28, secondary_done
    wfi
    b wait_own_irq
secondary_done:
    msr daifset, #2
    mov x0, #CYCLE_BIT      // leave an asserted request behind when powering off
    msr pmovsset_el0, x0
    msr pmintenset_el1, x0
    adr x0, done
    mov x1, #1
    str x1, [x0]
    mov w0, #2
    movk w0, #0x8400, lsl #16 // PSCI CPU_OFF, SMC32, does not return
    smc #0
    b fail
fresh:
    // Physical and virtual counters must share an epoch on every CPU_ON, not
    // merely tick at the same rate. x22 identifies this independent checkpoint.
    mov x22, #9
    isb
    mrs x1, cntvct_el0
    mrs x0, cntpct_el0
    isb
    mrs x2, cntvct_el0
    cmp x0, x1
    b.lo fail
    cmp x0, x2
    b.hi fail
    mov x22, #0           // diagnostic checkpoint within fresh-state validation
    mrs x0, pmcr_el0
    cmp x0, #0x40           // N=0, LC=1, E=0
    b.ne fail
    mov x22, #1           // diagnostic checkpoint within fresh-state validation
    mrs x0, pmccntr_el0
    cbnz x0, fail
    mov x22, #2           // diagnostic checkpoint within fresh-state validation
    mrs x0, pmovsclr_el0
    cbnz x0, fail
    mov x22, #3           // diagnostic checkpoint within fresh-state validation
    mrs x0, pmintenset_el1
    cbnz x0, fail
    mov x22, #4           // diagnostic checkpoint within fresh-state validation
    mrs x0, pmuserenr_el0
    cbnz x0, fail
    mov x22, #5           // diagnostic checkpoint within fresh-state validation
    mrs x0, mdscr_el1
    mov x1, #(MDSCR_MONITORS | 1) // MDE/KDE/SS must reset
    tst x0, x1
    b.ne fail
    mov x22, #6           // diagnostic checkpoint within fresh-state validation
    mrs x0, dbgbcr0_el1
    cmp x0, #(15 << 5)     // BAS[8:5] is RES1 in AArch64-only; all other controls clear
    b.ne fail
    mov x22, #7           // diagnostic checkpoint within fresh-state validation
    mrs x0, dbgbvr0_el1
    cbnz x0, fail
    mov x22, #8           // diagnostic checkpoint within fresh-state validation
    mrs x0, dbgbvr1_el1
    cbnz x0, fail
    mov x22, #9           // diagnostic checkpoint within fresh-state validation
    mrs x0, dbgwcr0_el1
    cbnz x0, fail
    mov x22, #10           // diagnostic checkpoint within fresh-state validation
    mrs x0, dbgwvr0_el1
    cbnz x0, fail
    ret
dirty:
    mov x0, #0x1234         // distinctive writable value, no event counters exist
    msr pmccntr_el0, x0
    mov x0, #15             // all baseline PMUSERENR permissions
    msr pmuserenr_el0, x0
    mov x0, #CYCLE_BIT
    msr pmcntenset_el0, x0
    msr pmovsset_el0, x0    // sticky overflow request independent of counter state
    msr pmintenset_el1, x0
    mov x0, #1
    msr pmcr_el0, x0
    mov x0, #0x1000         // unused guest address; deliberately never executed/accessed
    msr dbgbvr0_el1, x0
    msr dbgwvr0_el1, x0
    mov x0, #0x2000         // dirty a second bank to catch slot-zero-only resets
    msr dbgbvr1_el1, x0
    mov x0, #0x1e3          // DBGBCR: BAS=15, PMC=EL1, E=1
    msr dbgbcr0_el1, x0
    mov x0, #0x1ff3         // DBGWCR: BAS=255, LSC=store, PAC=EL1, E=1
    msr dbgwcr0_el1, x0
    mov x0, #MDSCR_MONITORS
    msr mdscr_el1, x0
    ret
irq_setup:
    adr x0, vectors
    msr vbar_el1, x0
    mov x0, #0x08000000     // virt GICD base
    mov w1, #0x12          // ARE[4] | EnableGrp1[1]
    str w1, [x0]
    mrs x1, mpidr_el1
    and x1, x1, #255       // logical affinity is Aff0 on this board
    mov x0, #0x080a0000     // first GICR frame
    add x0, x0, x1, lsl #17 // GICR frame stride is 128 KiB per CPU
    str wzr, [x0, #0x14]   // WAKER.ProcessorSleep=0
    add x0, x0, #0x10000   // SGI/PPI frame within the redistributor
    mov w1, #-1
    str w1, [x0, #0x80]    // IGROUPR0: Group1 nonsecure
    mov w1, #(1 << PMU_INTID)
    str w1, [x0, #0x100]   // ISENABLER0
    mov x0, #255
    msr icc_pmr_el1, x0
    mov x0, #1
    msr icc_igrpen1_el1, x0
    ret
irq_handler:
    mrs x2, mpidr_el1
    and x2, x2, #255
    cbz x2, fail           // primary's PMU is disabled and must never interrupt
    mrs x0, icc_iar1_el1
    cmp x0, #PMU_INTID
    b.ne fail
    mrs x1, pmovsclr_el0
    tbz x1, #31, fail
    mov x1, #CYCLE_BIT
    msr pmovsclr_el0, x1
    msr pmintenclr_el1, x1
    msr icc_eoir1_el1, x0
    mov x28, #1
    eret
fail:
    mov x25, x0            // preserve the rejected register value for diagnostics
    // Failure on a secondary must remain visible even before its UART setup.
    uart_init
    adr x0, done
    mov x1, #2
    str x1, [x0]
    emit 70                // F, CPU affinity, and fresh-state checkpoint
    mrs x0, mpidr_el1
    and x0, x0, #255
    add x0, x0, #48
    str w0, [x10]
    add x0, x22, #48
    str w0, [x10]
    emit 32                // space before the register value
    adr x27, hex_digits
    mov x26, #16           // sixteen nibbles of a 64-bit value
print_failure_value:
    lsr x0, x25, #60
    ldrb w0, [x27, x0]
    strb w0, [x10]
    lsl x25, x25, #4
    subs x26, x26, #1
    b.ne print_failure_value
    emit 10
    off
hex_digits:
    .ascii "0123456789abcdef"
.balign 2048
vectors:
    .rept 5
    b fail
    .balign 128
    .endr
    b irq_handler          // EL1h IRQ at VBAR+0x280
    .balign 128
    .rept 10
    b fail
    .balign 128
    .endr
.section .data
.balign 8
done:
    .quad 0
