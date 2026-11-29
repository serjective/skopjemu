// Independent AArch64 PMUv3 fixture. Assembler register names avoid sharing
// production selector constants. All handlers use only general registers.
.include "common.inc"
.equ PMU_INTID, 23             // board wiring: PPI7 = INTID16+7
.equ PMCR_RESET, ((6 << 11) | (1 << 6)) // six event counters, LC=1
.equ PMCR_E, 1
.equ PMU_CYCLE, (1 << 31)
.equ EVENT_RETIRED, 8
.equ EVENT_SOFTWARE, 0
.equ GICD_BASE, 0x08000000
.equ GICR_BASE, 0x080a0000
.equ GICR_SGI_BYTES, 0x10000
.equ UART_FR, 0x18
.equ UART_RX_EMPTY, (1 << 4)
.section .text.start,"ax"
.global _start
_start:
    uart_init
    adr x0, vectors
    msr vbar_el1, x0
    mrs x0, id_aa64dfr0_el1
    ubfx x0, x0, #8, #4       // PMUVer[11:8], baseline PMUv3=1
    cmp x0, #1
    b.ne fail
    mrs x0, pmcr_el0
    mov x1, #PMCR_RESET
    cmp x0, x1
    b.ne fail
    mrs x0, pmcntenset_el0
    cbnz x0, fail
    mrs x0, pmovsclr_el0
    cbnz x0, fail
    mrs x0, pmintenset_el1
    cbnz x0, fail
    mrs x0, pmuserenr_el0
    cbnz x0, fail
    mrs x0, pmccntr_el0
    cbnz x0, fail
    mrs x0, pmevcntr0_el0
    cbnz x0, fail

    mov x0, #EVENT_RETIRED
    msr pmevtyper0_el0, x0
    mov x0, #PMU_CYCLE
    orr x0, x0, #1           // enable cycle counter and event counter0
    msr pmcntenset_el0, x0
    mov x0, #PMCR_E
    msr pmcr_el0, x0
    isb
    mrs x2, pmevcntr0_el0
    .rept 8
    nop
    .endr
    mrs x3, pmevcntr0_el0
    sub x3, x3, x2
    cmp x3, #9                // first MRS retires after reading, then eight NOPs
    b.ne fail
    mrs x2, pmccntr_el0
    nop
    mrs x3, pmccntr_el0
    cmp x3, x2
    b.ls fail

    mov x9, #GICD_BASE
    mov w0, #0x12            // GICD_CTLR: ARE[4] | EnableGrp1[1]
    str w0, [x9]
    mov x9, #GICR_BASE
    str wzr, [x9, #0x14]     // GICR_WAKER: clear ProcessorSleep
    add x9, x9, #GICR_SGI_BYTES
    mov w0, #-1
    str w0, [x9, #0x80]      // IGROUPR0: Group1 nonsecure
    mov w0, #(1 << PMU_INTID)
    str w0, [x9, #0x100]     // ISENABLER0: enable PMU PPI
    mov x0, #255             // ICC_PMR: admit priorities 0..254
    msr icc_pmr_el1, x0
    mov x0, #1
    msr icc_igrpen1_el1, x0
    mov x20, #0              // handler completion
    mov x0, #EVENT_SOFTWARE
    msr pmevtyper1_el0, x0
    mov w0, #-1              // 32-bit counter at its maximum, next increment wraps
    msr pmevcntr1_el0, x0
    mov x0, #2               // bit1: event counter1
    msr pmcntenset_el0, x0
    msr pmintenset_el1, x0
    msr pmswinc_el0, x0
    msr daifclr, #2          // unmask IRQ; masked overflow must have been retained
wait_irq:
    cbnz x20, passed
    wfi
    b wait_irq
passed:
    mrs x0, pmevcntr1_el0
    cbnz x0, fail
    emit 80                  // P
    emit 77                  // M
    emit 85                  // U
    emit 10                  // LF
    // Dirty state deliberately survives until reset. Each new epoch reruns the
    // zero-state assertions above, through both host reset and guest PSCI reset.
    mov x0, #15
    msr pmuserenr_el0, x0
input:
    ldr w0, [x10, #UART_FR]
    tst w0, #UART_RX_EMPTY
    b.ne input
    ldr w0, [x10]
    cmp w0, #114              // ASCII r: guest reset
    b.eq reset
    cmp w0, #113              // ASCII q: poweroff
    b.ne input
    off
reset:
    mov w0, #9
    movk w0, #0x8400, lsl #16 // PSCI SYSTEM_RESET SMC32 function
    smc #0
    b fail
handler:
    mrs x0, icc_iar1_el1
    cmp x0, #PMU_INTID
    b.ne fail
    mrs x1, pmovsclr_el0
    tst x1, #2                // overflow of event counter1
    b.eq fail
    mov x1, #2
    msr pmovsclr_el0, x1
    msr pmintenclr_el1, x1
    mov x20, #1
    msr icc_eoir1_el1, x0
    eret
fail:
    emit 70                  // F
    off
.balign 2048                 // VBAR: sixteen 128-byte entries
vectors:
    .rept 5
    b fail
    .balign 128
    .endr
    b handler                // EL1h IRQ entry at +0x280
    .balign 128
    .rept 10
    b fail
    .balign 128
    .endr
