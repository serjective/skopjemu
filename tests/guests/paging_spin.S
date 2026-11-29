.include "common.inc"
// One L0 and one L1 table in scratch RAM below the image. The L1 entries
// identity-map low devices and RAM; MAIR index 1 is normal memory.
.equ table_l0, 0x40010000
.equ table_l1, 0x40011000
.equ valid_table, 3
.equ access_flag, (1 << 10)
.equ normal_attribute, (1 << 2)
.section .text.start,"ax"
.global _start
_start:
 uart_init
 mov x1, #table_l0
 mov x2, #512
1: stp xzr, xzr, [x1], #16
 subs x2, x2, #1
 b.ne 1b
 mov x1, #table_l0
 ldr x2, =(table_l1 | valid_table)
 str x2, [x1]
 ldr x1, =table_l1
 mov x2, #(access_flag | 1)
 str x2, [x1]
 ldr x2, =(0x40000000 | access_flag | normal_attribute | 1)
 str x2, [x1, #8]
 mov x0, #0xff00
 msr MAIR_EL1, x0
 mov x0, #16 // T0SZ=16: 48-bit low VA space.
 movk x0, #0x80, lsl #16 // EPD1: no high-region walks.
 msr TCR_EL1, x0
 mov x0, #table_l0
 msr TTBR0_EL1, x0
 dsb sy
 tlbi vmalle1
 dsb sy
 isb
 mrs x0, SCTLR_EL1
 orr x0, x0, #1 // M: enable stage-1 translation.
 msr SCTLR_EL1, x0
 isb
 emit 80 // P confirms translation is active before lifecycle checks begin.
2: b 2b
