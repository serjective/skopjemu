// Both online CPUs must agree with the native CNTVCT time domain, including
// after host pause/resume. The secondary deliberately stays alive and spins;
// CPU_ON alone would miss a broken clock-offset update on an existing vCPU.
.include "common.inc"
.equ UART_FR, 0x18          // PL011 flag register offset from the UART base
.equ UART_RX_EMPTY, (1 << 4) // UARTFR.RXFE: no received byte to consume
.macro clock_agreement
    isb
    mrs x1, cntvct_el0
    mrs x0, cntpct_el0       // host-emulated physical counter
    isb
    mrs x2, cntvct_el0
    cmp x0, x1
    b.lo fail
    cmp x0, x2
    b.hi fail
.endm
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov x28, #0             // failure marker identifies the logical CPU
    adr x19, request
    adr x20, reply
    mov x21, #1
    stlr x21, [x19]
    mov x1, #1
    adr x2, secondary
    mov x3, #0
    mov w0, #3
    movk w0, #0xc400, lsl #16 // PSCI CPU_ON, SMC64
    smc #0
    cbnz x0, fail
    clock_agreement
    bl wait_reply
    emit 75                 // K: both CPUs validated their counter domain
    emit 10
input:
    ldr w0, [x10, #UART_FR]
    tst w0, #UART_RX_EMPTY
    b.ne input
    ldr w0, [x10]
    cmp w0, #99             // c: repeat checks without restarting either CPU
    b.eq check
    cmp w0, #114            // r: PSCI SYSTEM_RESET
    b.eq reset
    cmp w0, #113            // q: PSCI SYSTEM_OFF
    b.ne input
    off
check:
    clock_agreement
    add x21, x21, #1
    stlr x21, [x19]
    bl wait_reply
    emit 99                 // c: primary and secondary both completed
    emit 10
    b input
wait_reply:
    ldar x0, [x20]
    cmp x0, x21
    b.ne wait_reply
    ret
reset:
    mov w0, #9
    movk w0, #0x8400, lsl #16 // PSCI SYSTEM_RESET, SMC32
    smc #0
    b fail
secondary:
    mov x10, #0x09000000    // PL011 physical base for diagnostics only
    mov x28, #1
    adr x19, request
    adr x20, reply
    mov x22, #0             // last completed generation
wait_request:
    ldar x21, [x19]
    cmp x21, x22
    b.eq wait_request
    clock_agreement
    mov x22, x21
    stlr x22, [x20]
    b wait_request
fail:
    emit 70                 // F followed by the CPU digit
    add w0, w28, #48
    strb w0, [x10]
    emit 10
    off
.section .data,"aw"
.balign 8                   // naturally aligned shared 64-bit generations
request: .quad 0
reply: .quad 0
