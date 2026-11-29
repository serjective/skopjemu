 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 uart_init
 mov x9, #0x08000000 // virt GICD physical base
 mov w0, #0x12 // GICD_CTLR: ARE[4] and EnableGrp1[1]
 str w0, [x9]
 mov x9, #0x080a0000 // sole GICR physical base
 str wzr, [x9, #0x14] // GICR_WAKER: clear ProcessorSleep
 add x9, x9, #0x10, lsl #12 // +64 KiB: GICR SGI/PPI frame
 mov w0, #1
 str w0, [x9, #0x80] // IGROUPR0: Group 1 nonsecure
 str w0, [x9, #0x100] // ISENABLER0: enable the selected INTID
 mov x0, #255 // ICC_PMR: admit priorities 0..254
 msr ICC_PMR_EL1, x0
 mov x0, #1
 msr ICC_IGRPEN1_EL1, x0
 msr ICC_SGI1R_EL1, x0
 // Leave PSTATE.I masked. The pending SGI must still wake WFI immediately.
 mrs x20, CNTVCT_EL0
 mrs x21, CNTFRQ_EL0
 add x22, x20, x21
 msr CNTV_CVAL_EL0, x22
 msr CNTV_CTL_EL0, x0
 wfi
 mrs x23, CNTVCT_EL0
 cmp x23, x22
 b.hs fail
 emit 87 // ASCII W
 emit 10 // ASCII LF
 off
fail:
 emit 70 // ASCII F (failure)
 emit 10 // ASCII LF
 off
