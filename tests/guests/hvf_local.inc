.include "common.inc"
.equ UART_BASE, 0x09000000 // PL011 guest physical base; UARTDR is at offset zero
.equ GICD_BASE, 0x08000000
.equ GICR_BASE, 0x080a0000
.equ GICR_STRIDE_SHIFT, 17  // 128 KiB per redistributor
.equ GICR_SGI_OFFSET, 0x10000
.equ GICR_WAKER, 0x14
.equ GIC_IGROUPR0, 0x80
.equ GIC_ISENABLER0, 0x100
.equ GIC_ISPENDR0, 0x200
.equ GICD_GROUP1, ((1 << 4) | (1 << 1)) // ARE_NS | EnableGrp1NS
.equ PMU_INTID, 23         // PPI7, banked independently for every CPU
.equ TIMER_INTID, 27       // PPI11, native virtual timer
.equ PHYSICAL_TIMER_INTID, 30 // PPI14, board-emulated nonsecure physical timer
.equ CYCLE_BIT, (1 << 31)  // PMU cycle enable/interrupt/overflow register bit
.equ PMCR_ENABLE, 1
.equ TIMER_ENABLE, 1      // CNTV_CTL/CNTP_CTL.ENABLE[0], IMASK[1] clear
.equ STACK_SHIFT, 10      // 1 KiB per CPU; handler saves four scratch registers
.equ IRQ_SAVE_BYTES, (4 * 8) // X0..X3, maintaining the 16-byte SP alignment
.equ SLOT_SHIFT, 3        // naturally aligned 64-bit phase publication
.equ PHASE_ASSERTED, 1
.equ PHASE_CHECKED_HIGH, 2
.equ PHASE_CLEARED, 3
.equ PHASE_CHECKED_LOW, 4
.equ PHASE_INTERRUPTED, 5
.equ PMU_OVERFLOW_HZ, 500 // negative CNTFRQ/500 overflows after two milliseconds
.equ TIMER_DEADLINE_HZ, 200 // each timer fires after five milliseconds
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov x0, #GICD_BASE
    mov w1, #GICD_GROUP1
    str w1, [x0]
    mov x19, #1
start_peer:
    mov w0, #3
    movk w0, #0xc400, lsl #16 // PSCI CPU_ON64, function 0xc4000003
    mov x1, x19
    adr x2, secondary
    mov x3, x19             // affinity passed as PSCI context in secondary X0
    smc #0
    cbnz x0, fail
    add x19, x19, #1
    cmp x19, #CPU_COUNT
    b.lo start_peer
    mov x0, #0
secondary:
    mov x19, x0
    adr x1, stacks
    add x2, x19, #1
    add x1, x1, x2, lsl #STACK_SHIFT
    mov sp, x1
    adr x0, vectors
    msr vbar_el1, x0
    mov x9, #GICR_BASE
    add x9, x9, x19, lsl #GICR_STRIDE_SHIFT
    str wzr, [x9, #GICR_WAKER] // wake this redistributor
    add x9, x9, #GICR_SGI_OFFSET
    mov w0, #-1            // every private interrupt belongs to nonsecure Group1
    str w0, [x9, #GIC_IGROUPR0]
    mov w0, #((1 << PMU_INTID) | (1 << TIMER_INTID) | (1 << PHYSICAL_TIMER_INTID))
    str w0, [x9, #GIC_ISENABLER0]
    mov x0, #255           // ICC_PMR permits priorities 0..254
    msr icc_pmr_el1, x0
    mov x0, #1
    msr icc_igrpen1_el1, x0

    // Keep CPU IRQ delivery masked while every CPU examines every other bank.
    // A release flag after a PMU write must never become visible before its
    // level reaches the GIC. No IAR acknowledgment latches a pending IRQ here.
    mov x0, #CYCLE_BIT
    msr pmintenset_el1, x0
    msr pmovsset_el0, x0
    mov x22, #PHASE_ASSERTED
    bl publish_and_wait
    // GIC uses INTID bit numbers, not the PMU register's cycle-counter bit.
    mov x24, #(1 << PMU_INTID)
    bl check_banks
    mov x22, #PHASE_CHECKED_HIGH
    bl publish_and_wait
    mov x0, #CYCLE_BIT
    msr pmovsclr_el0, x0
    mov x22, #PHASE_CLEARED
    bl publish_and_wait
    mov x24, #0
    bl check_banks
    mov x22, #PHASE_CHECKED_LOW
    bl publish_and_wait

    // Each bank must receive exactly one elapsed overflow and one IRQ from
    // each timer channel during local reads. The physical timer depends on
    // board polling, so the watchdog must preserve progress for that path too.
    mov x25, #0            // physical-timer IRQ count
    mov x26, #0            // virtual-timer IRQ count, intentionally changed by handler
    mov x27, #0            // PMU IRQ count, likewise
    mrs x0, cntfrq_el0
    mov x1, #PMU_OVERFLOW_HZ
    udiv x0, x0, x1
    neg x0, x0
    msr pmccntr_el0, x0
    mov x0, #CYCLE_BIT
    msr pmcntenset_el0, x0
    mov x0, #PMCR_ENABLE
    msr pmcr_el0, x0
    mrs x0, cntfrq_el0
    mov x1, #TIMER_DEADLINE_HZ
    udiv x0, x0, x1
    msr cntv_tval_el0, x0
    msr cntp_tval_el0, x0
    mov x0, #TIMER_ENABLE
    msr cntv_ctl_el0, x0
    msr cntp_ctl_el0, x0
    isb
    msr daifclr, #2        // unmask IRQ only after all handler counters are ready
wait_interrupts:
    mrs x0, pmccntr_el0
    cmp x25, #1
    b.ne wait_interrupts
    cmp x26, #1
    b.ne wait_interrupts
    cmp x27, #1
    b.ne wait_interrupts
    mov x22, #PHASE_INTERRUPTED
    bl publish_and_wait
    cbnz x19, local_forever
    mov x10, #UART_BASE    // secondary handlers never use the UART
    emit 76               // L plus CPU count marks all checks complete
    emit (48 + CPU_COUNT)
    emit 10
local_forever:
    // No MMIO, WFI or other voluntary checkpoint. Host pause/reset/stop must
    // still release every owner through the independent watchdog and gate.
    mrs x0, pmccntr_el0
    b local_forever

publish_and_wait:
    adr x4, phases
    add x5, x4, x19, lsl #SLOT_SHIFT
    stlr x22, [x5]
    mov x5, #0
wait_peer:
    add x6, x4, x5, lsl #SLOT_SHIFT
    ldar x7, [x6]
    mrs x0, pmccntr_el0    // exercise local continuation even during rendezvous
    cmp x7, x22
    b.lo wait_peer
    add x5, x5, #1
    cmp x5, #CPU_COUNT
    b.lo wait_peer
    ret
check_banks:
    mov x4, #0
    mov x5, #GICR_BASE
    add x5, x5, #GICR_SGI_OFFSET
next_bank:
    add x6, x5, x4, lsl #GICR_STRIDE_SHIFT
    ldr w7, [x6, #GIC_ISPENDR0]
    and x7, x7, #(1 << PMU_INTID)
    cmp x7, x24
    b.ne fail
    add x4, x4, #1
    cmp x4, #CPU_COUNT
    b.lo next_bank
    ret
irq_handler:
    stp x0, x1, [sp, #-IRQ_SAVE_BYTES]!
    stp x2, x3, [sp, #16]  // second pair follows two eight-byte registers
    mrs x0, icc_iar1_el1
    cmp x0, #PMU_INTID
    b.eq pmu_irq
    cmp x0, #PHYSICAL_TIMER_INTID
    b.eq physical_timer_irq
    cmp x0, #TIMER_INTID
    b.ne fail
    cbnz x26, fail
    add x26, x26, #1
    msr cntv_ctl_el0, xzr  // deassert timer before deactivating its GIC interrupt
    isb
    b end_irq
physical_timer_irq:
    cbnz x25, fail
    add x25, x25, #1
    msr cntp_ctl_el0, xzr
    isb
    b end_irq
pmu_irq:
    cbnz x27, fail
    add x27, x27, #1
    mov x1, #CYCLE_BIT
    msr pmovsclr_el0, x1
    msr pmintenclr_el1, x1
end_irq:
    msr icc_eoir1_el1, x0
    ldp x2, x3, [sp, #16]
    ldp x0, x1, [sp], #IRQ_SAVE_BYTES
    eret
fail:
    uart_init
    emit 70               // F on any CPU is a failed architectural expectation
    emit 10
    off
.balign 2048              // sixteen 128-byte AArch64 exception-vector slots
vectors:
    .rept 5
    b fail
    .balign 128
    .endr
    b irq_handler         // current EL with SPx: IRQ slot at VBAR + 0x280
    .balign 128
    .rept 10
    b fail
    .balign 128
    .endr
.section .bss,"aw",%nobits
.balign 64
phases: .space CPU_COUNT * (1 << SLOT_SHIFT)
.balign 16                // AArch64 SP must remain 16-byte aligned
stacks: .space CPU_COUNT * (1 << STACK_SHIFT)
