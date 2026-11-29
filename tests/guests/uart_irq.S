 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 uart_init
 mov x9, #0x08000000 // virt GICD physical base
 mov w0, #0x12 // GICD_CTLR: ARE[4] and EnableGrp1[1]
 str w0, [x9]
 mov w0, #2 // bit 1 of distributor bank 1 selects INTID 33
 str w0, [x9, #0x84] // GICD_IGROUPR1
 str w0, [x9, #0x104] // GICD_ISENABLER1
 mov x9, #0x080a0000 // sole GICR physical base
 str wzr, [x9, #0x14] // GICR_WAKER: clear ProcessorSleep
 mov x0, #255 // ICC_PMR: admit priorities 0..254
 msr ICC_PMR_EL1, x0
 mov x0, #1
 msr ICC_IGRPEN1_EL1, x0
 adr x0, vectors
 msr VBAR_EL1, x0
 mov x20, #0
 mov w0, #0x10
 str w0, [x10, #0x38] // UARTIMSC: RXIM[4] for single-byte input
 msr DAIFClr, #2 // immediate bit 1 clears PSTATE.I
wait:
 cbnz x20, done
 wfi
 b wait
done:
 emit 10 // ASCII LF
 off
handler:
 stp x0, x1, [sp, #-16]!
 mrs x0, ICC_IAR1_EL1
 cmp x0, #33 // UART SPI1 (INTID 32+1)
 b.ne fail
 ldr w1, [x10]
 strb w1, [x10]
 str wzr, [x10, #0x38]
 mov x20, #1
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
