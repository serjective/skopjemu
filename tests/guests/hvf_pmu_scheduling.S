// Regression for treating each host-completed PMU access as a CPU timeslice.
// A native busy loop on CPU 1 must share time with CPU 0, not consume a whole
// 10-ms quantum between every PMCCNTR read on CPU 0. This is a throughput bound,
// not an architectural counter frequency or a requirement for precise timing.
.include "common.inc"
.equ COUNTER_READS, 1024
.equ COMPLETION_SECONDS, 2 // ample Debug/loaded-host margin; old path takes ~10 s
.equ PMCR_ENABLE, 1         // PMCR_EL0.E[0]: enable the PMU counter set
.equ CYCLE_ENABLE, (1 << 31) // PMCNTENSET_EL0.C[31]: enable the cycle counter
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov x1, #1              // logical CPU affinity 1
    adr x2, secondary
    mov x3, #0              // unused PSCI startup context
    mov w0, #3
    movk w0, #0xc400, lsl #16 // PSCI CPU_ON, SMC64 function 0xc4000003
    smc #0
    cbnz x0, fail
    adr x19, ready
wait_ready:
    ldar x0, [x19]
    cbz x0, wait_ready
    mov x0, #PMCR_ENABLE
    msr pmcr_el0, x0
    mov x0, #CYCLE_ENABLE
    msr pmcntenset_el0, x0
    mrs x20, cntfrq_el0
    mov x0, #COMPLETION_SECONDS
    mul x20, x20, x0        // timeout in guest virtual-counter ticks
    mov x21, #COUNTER_READS
    isb
    mrs x22, cntvct_el0
read_counters:
    mrs x0, pmccntr_el0
    subs x21, x21, #1
    b.ne read_counters
    isb
    mrs x0, cntvct_el0
    sub x0, x0, x22
    cmp x0, x20
    b.hs fail
    emit 80                 // P: completed within the generous scheduling bound
    emit 10
    off
fail:
    emit 70                 // F
    emit 10
    off
secondary:
    adr x1, ready
    mov x0, #1
    stlr x0, [x1]
spin:
    // Deliberately no WFI/WFE or host trap: only the watchdog bounds this CPU.
    b spin
.section .data,"aw"
.balign 8                   // naturally aligned shared 64-bit ready flag
ready: .quad 0
