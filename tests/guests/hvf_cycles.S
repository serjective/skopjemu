.include "common.inc"
.equ CYCLE_BIT, (1 << 31)
.equ PMCR_E, 1
.equ PMCR_C, 4
.equ PMU_INTID, 23             // PPI7 on the virt board
.equ ESR_PMU_READ, ((0x18 << 26) | (1 << 25) | (3 << 20) | (3 << 14) | (9 << 10) | (5 << 5) | (13 << 1) | 1) // EC/IL and original MRS ISS fields
.equ UART_FR, 0x18
.equ UART_RX_EMPTY, (1 << 4)
.section .text.start,"ax"
.global _start
_start:
    uart_init
    adr x0, vectors
    msr vbar_el1, x0
    mrs x0, id_aa64dfr0_el1
    ubfx x0, x0, #8, #4       // PMUVer[11:8] remains zero
    cbnz x0, fail
    mrs x0, pmcr_el0
    cmp x0, #0x40            // N=0, LC[6]=1, all writable controls reset
    b.ne fail
    mrs x0, pmceid0_el0
    cbnz x0, fail
    mrs x0, pmceid1_el0
    cbnz x0, fail
    mrs x0, pmccntr_el0
    cbnz x0, fail
    mrs x0, pmcntenset_el0
    cbnz x0, fail
    mrs x0, pmintenset_el1
    cbnz x0, fail
    mrs x0, pmovsclr_el0
    cbnz x0, fail
    mrs x0, pmuserenr_el0
    cbnz x0, fail

    // The cycle source and CNTVCT use the same units. Bracket each PMCCNTR
    // access with timer reads; the measured delta must lie inside those bounds.
    mov x0, #CYCLE_BIT
    msr pmcntenset_el0, x0
    mov x0, #PMCR_E
    msr pmcr_el0, x0
    bl sample_start
    mrs x0, cntfrq_el0
    mov x1, #1000            // one millisecond, independent of host timer rate
    udiv x0, x0, x1
    add x0, x26, x0
wait_time:
    mrs x1, cntvct_el0
    cmp x1, x0
    b.lo wait_time
    bl sample_check
    mov x0, #CYCLE_BIT
    msr pmcntenclr_el0, x0
    mrs x2, pmccntr_el0
    .rept 16
    nop
    .endr
    mrs x3, pmccntr_el0
    cmp x2, x3              // per-counter disable freezes its value
    b.ne fail
    mov x0, #PMCR_C
    msr pmcr_el0, x0        // reset, with E=0
    mrs x0, pmccntr_el0
    cbnz x0, fail

    // EL0 denial must enter guest EL1 with original ISS/PC, without changing X5.
    mov x20, #0             // exception phase: denied MRS
    mov x5, #99
    adr x0, denied_read
    msr elr_el1, x0
    msr spsr_el1, xzr       // EL0t
    eret
denied_read:
    mrs x5, pmccntr_el0
    b fail
after_denied:
    cmp x5, #99
    b.ne fail
    mov x0, #0x1234         // distinctive frozen cycle value for an allowed read
    msr pmccntr_el0, x0
    mov x0, #4              // PMUSERENR.CR permits EL0 cycle reads only
    msr pmuserenr_el0, x0
    mov x20, #1             // exception phase: return through SVC
    adr x0, allowed_read
    msr elr_el1, x0
    msr spsr_el1, xzr
    eret
allowed_read:
    mrs x5, pmccntr_el0
    svc #0
    b fail
after_allowed:
    mov x0, #0x1234
    cmp x5, x0
    b.ne fail
    msr pmuserenr_el0, xzr

    // GIC distributor and CPU0 redistributor: Group1, level PPI7 enabled.
    mov x9, #0x08000000     // virt GICD base
    mov w0, #0x12          // ARE[4] | EnableGrp1[1]
    str w0, [x9]
    mov x9, #0x080a0000     // CPU0 GICR base
    str wzr, [x9, #0x14]   // GICR_WAKER: clear ProcessorSleep
    add x9, x9, #0x10000   // GICR SGI/PPI frame
    mov w0, #-1
    str w0, [x9, #0x80]    // IGROUPR0: Group1 nonsecure
    mov w0, #(1 << PMU_INTID)
    str w0, [x9, #0x100]   // ISENABLER0
    mov x0, #255           // ICC_PMR: permit priorities 0..254
    msr icc_pmr_el1, x0
    mov x0, #1
    msr icc_igrpen1_el1, x0
    mrs x0, cntfrq_el0
    mov x1, #500           // overflow two milliseconds after counting begins
    udiv x0, x0, x1
    neg x0, x0
    msr pmccntr_el0, x0
    mov x0, #CYCLE_BIT
    msr pmcntenset_el0, x0
    msr pmintenset_el1, x0
    mov x20, #0            // IRQ handler completion flag
    mov x0, #PMCR_E
    msr pmcr_el0, x0
    msr daifclr, #2        // unmask IRQ
wait_irq:
    cbnz x20, ready
    wfi                    // elapsed cycles must continue while the CPU is idle
    b wait_irq
ready:
    emit 67               // C
    emit 10
input:
    ldr w0, [x10, #UART_FR]
    tst w0, #UART_RX_EMPTY
    b.ne input
    ldr w0, [x10]
    cmp w0, #115           // s: sample before host pause
    b.eq start_sample
    cmp w0, #99            // c: compare after host resume
    b.eq check_sample
    cmp w0, #114           // r: guest reset
    b.eq reset
    cmp w0, #113           // q: poweroff
    b.ne input
    off
start_sample:
    bl sample_start
    emit 115
    emit 10
    b input
check_sample:
    bl sample_check
    emit 99
    emit 10
    b input
reset:
    mov w0, #9
    movk w0, #0x8400, lsl #16 // PSCI SYSTEM_RESET, SMC32
    smc #0
    b fail
sample_start:
    isb
    mrs x24, cntvct_el0
    mrs x25, pmccntr_el0
    isb
    mrs x26, cntvct_el0
    ret
sample_check:
    isb
    mrs x27, cntvct_el0
    mrs x28, pmccntr_el0
    isb
    mrs x29, cntvct_el0
    sub x28, x28, x25
    sub x27, x27, x26
    sub x29, x29, x24
    cmp x28, x27
    b.lo fail
    cmp x28, x29
    b.hi fail
    ret
sync_handler:
    mrs x0, esr_el1
    mrs x1, elr_el1
    cbnz x20, svc_handler
    // ESR: system-register trap EC=0x18, IL=1; original PMCCNTR MRS to X5.
    movz x2, #(ESR_PMU_READ & 0xffff)
    movk x2, #(ESR_PMU_READ >> 16), lsl #16
    cmp x0, x2
    b.ne fail
    adr x2, denied_read
    cmp x1, x2
    b.ne fail
    adr x1, after_denied
    b return_kernel
svc_handler:
    lsr x0, x0, #26
    cmp x0, #0x15          // SVC from AArch64
    b.ne fail
    adr x1, after_allowed
return_kernel:
    msr elr_el1, x1
    mov x0, #0x3c5         // EL1h with DAIF masked
    msr spsr_el1, x0
    eret
irq_handler:
    mrs x0, icc_iar1_el1
    cmp x0, #PMU_INTID
    b.ne fail
    mrs x1, pmovsclr_el0
    tbz x1, #31, fail
    mov x1, #CYCLE_BIT
    msr pmovsclr_el0, x1
    msr pmintenclr_el1, x1
    msr icc_eoir1_el1, x0
    mov x20, #1
    eret
fail:
    emit 70               // F
    off
.balign 2048              // sixteen 128-byte vector slots
vectors:
    .rept 4
    b fail
    .balign 128
    .endr
    b fail                // EL1h synchronous is unexpected here
    .balign 128
    b irq_handler
    .balign 128
    .rept 2
    b fail
    .balign 128
    .endr
    b sync_handler        // EL0 A64 synchronous
    .balign 128
    .rept 7
    b fail
    .balign 128
    .endr
