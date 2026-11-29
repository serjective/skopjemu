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
 mov w0, #-1
 str w0, [x9, #0x80] // IGROUPR0: Group 1 nonsecure
 mov w0, #(1 << 27)
 str w0, [x9, #0x100] // ISENABLER0: enable the selected INTID
 mov x0, #255 // ICC_PMR: admit priorities 0..254
 msr ICC_PMR_EL1, x0
 mov x0, #1
 msr ICC_IGRPEN1_EL1, x0
 adr x0, vectors
 msr VBAR_EL1, x0
 mov x20, #0
 mov x0, #24000 // 1 ms for interpreter CNTFRQ=24 MHz; HVF uses host ticks
 msr CNTV_TVAL_EL0, x0
 mov x0, #1
 msr CNTV_CTL_EL0, x0
 msr DAIFClr, #2 // immediate bit 1 clears PSTATE.I
wait:
 wfi
 cmp x20, #3
 b.ne wait
 emit 84 // ASCII T
 emit 10 // ASCII LF
 off
handler:
 stp x0, x1, [sp, #-16]!
 mrs x0, ICC_IAR1_EL1
 cmp x0, #27 // virtual timer PPI11 (INTID 16+11)
 b.ne fail
 add x20, x20, #1
 cmp x20, #3
 b.eq last
 mov x1, #24000 // same relative counter interval for the next IRQ
 msr CNTV_TVAL_EL0, x1
 b acknowledge
last:
 msr CNTV_CTL_EL0, xzr
acknowledge:
 msr ICC_EOIR1_EL1, x0
 ldp x0, x1, [sp], #16
 eret
fail:
 emit 70 // ASCII F (failure)
 off
 // VBAR: 2 KiB table, EL1h IRQ at 0x280; branch consumes four bytes.
 .balign 2048
vectors:
 .space 0x280
 b handler
 .space 0x800 - 0x284
