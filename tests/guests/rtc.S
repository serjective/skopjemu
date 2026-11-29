 .include "common.inc"
 .equ RTC_BASE, 0x09010000
 .equ RTC_DR, 0x00
 .equ RTC_MR, 0x04
 .equ RTC_LR, 0x08
 .equ RTC_CR, 0x0c
 .equ RTC_IMSC, 0x10
 .equ RTC_RIS, 0x14
 .equ RTC_MIS, 0x18
 .equ RTC_ICR, 0x1c
 .equ RTC_PID0, 0xfe0
 .equ RTC_INTID, 34
 .equ RTC_SPI_BIT, 1 << 2 // INTID 34 in distributor bank 1 (INTIDs 32..63)
 .equ UART_FR, 0x18
 .equ UART_RX_EMPTY, 1 << 4
 .section .text.start,"ax"
 .global _start
_start:
 uart_init
 mov x11, #RTC_BASE
 ldr w0, [x11, #RTC_PID0]
 cmp w0, #0x31 // PL031 part number low byte
 b.ne fail
 ldr w0, [x11, #RTC_CR]
 cbnz w0, fail
 ldr w0, [x11, #RTC_DR]
 cbnz w0, fail // bare profile reseeds RTC to zero on either reset path
 mov w0, #100 // fixture epoch, distinguish it from reset and wrapped values
 str w0, [x11, #RTC_LR]
 mov w0, #1
 str w0, [x11, #RTC_CR]
 mov x9, #0x08000000 // GIC distributor
 mov w0, #0x12 // ARE[4] | EnableGrp1[1]
 str w0, [x9]
 mov w0, #RTC_SPI_BIT
 str w0, [x9, #0x84] // GICD_IGROUPR1
 str w0, [x9, #0x104] // GICD_ISENABLER1
 mov x9, #0x080a0000 // GIC redistributor
 str wzr, [x9, #0x14] // GICR_WAKER: clear ProcessorSleep
 mov x0, #255 // ICC_PMR: admit all implemented normal priorities
 msr ICC_PMR_EL1, x0
 mov x0, #1
 msr ICC_IGRPEN1_EL1, x0
 adr x0, vectors
 msr VBAR_EL1, x0
 msr DAIFClr, #2 // clear PSTATE.I
 emit 'R'
command:
 ldr w0, [x10, #UART_FR]
 tst w0, #UART_RX_EMPTY
 b.ne command
 ldr w0, [x10]
 cmp w0, #'r'
 b.eq read_time
 cmp w0, #'a'
 b.eq alarm
 cmp w0, #'w'
 b.eq wrap_alarm
 cmp w0, #'b'
 b.eq reboot
 cmp w0, #'q'
 b.eq shutdown
 b fail
read_time:
 ldr w1, [x11, #RTC_DR]
 mov x2, #4
1:
 strb w1, [x10]
 lsr w1, w1, #8
 subs x2, x2, #1
 b.ne 1b
 b command
alarm:
 ldr w0, [x11, #RTC_DR]
 add w0, w0, #2 // fire two RTC seconds from now, via WFI
 b arm_alarm
wrap_alarm:
 mov w0, #-2 // 0xfffffffe: two seconds before unsigned wrap
 str w0, [x11, #RTC_LR]
 mov w0, #1 // match after three one-second edges across the wrap
arm_alarm:
 str w0, [x11, #RTC_MR]
 mov w0, #1
 str w0, [x11, #RTC_ICR]
 str w0, [x11, #RTC_IMSC]
 mov x20, #0
wait:
 cbnz x20, complete
 wfi
 b wait
complete:
 emit 'A'
 b command
handler:
 stp x0, x1, [sp, #-16]!
 mrs x0, ICC_IAR1_EL1
 cmp x0, #RTC_INTID
 b.ne fail
 ldr w1, [x11, #RTC_MIS]
 cmp w1, #1
 b.ne fail
 str wzr, [x11, #RTC_ICR] // writing zero must leave the alarm pending
 ldr w1, [x11, #RTC_RIS]
 cmp w1, #1
 b.ne fail
 str w1, [x11, #RTC_ICR]
 ldr w1, [x11, #RTC_MIS]
 cbnz w1, fail
 str wzr, [x11, #RTC_IMSC]
 mov x20, #1
 msr ICC_EOIR1_EL1, x0
 ldp x0, x1, [sp], #16
 eret
reboot:
 mov w0, #9
 movk w0, #0x8400, lsl #16 // PSCI SYSTEM_RESET, SMC32 standard service
 smc #0
 b fail
shutdown:
 off
fail:
 emit 'F'
 off
 // EL1h IRQ vector at VBAR+0x280 within a 2 KiB vector table.
 .balign 2048
vectors:
 .space 0x280
 b handler
 .space 0x800 - 0x284
