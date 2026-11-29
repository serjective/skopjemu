 .include "common.inc"
 .section .text.start,"ax"
 .global _start
_start:
 uart_init
 emit 82 // ASCII R: reset epoch started
loop:
 ldr w1, [x10, #0x18] // UARTFR.RXFE[4] means no input
 tbnz w1, #4, loop
 ldr w1, [x10]
 cmp w1, #114 // ASCII r
 b.eq reset
 cmp w1, #115 // ASCII s
 b.eq status
 cmp w1, #113 // ASCII q
 b.ne loop
 off
status:
 emit 83 // ASCII S: status reply
 b loop
reset:
 // PSCI SYSTEM_RESET: SMC32 function 0x84000009.
 mov w0, #9
 movk w0, #0x8400, lsl #16
 smc #0
 b .
