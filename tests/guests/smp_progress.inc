.include "common.inc"
// CPU0 never voluntarily yields: every HPPIR read traps to the board. Its peers
// must still execute native instructions and shut down the VM. This catches a
// batch-start/cancellation policy that continually admits only the busy CPU.
.equ WORK_ITERATIONS, 1000000 // bounded arithmetic work, no host-speed assertion
.equ PSCI_FAST64, 0xc400 // upper half of standard SMC64 fast-call IDs
.equ PSCI_FAST32, 0x8400 // upper half of standard SMC32 fast-call IDs
.equ UART_BASE, 0x09000000 // PL011 guest physical address; DR at offset zero
.equ CPU_SLOT_SHIFT, 3 // naturally aligned 64-bit per-CPU finished flags
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov x19, #1
start_peer:
    mov w0, #3 // PSCI CPU_ON64(target, entry, context)
    movk w0, #PSCI_FAST64, lsl #16
    mov x1, x19
    adr x2, peer
    mov x3, x19
    smc #0
    cbnz x0, fail
    add x19, x19, #1
    cmp x19, #CPU_COUNT
    b.ne start_peer
    adr x0, started
    mov x1, #1
    stlr x1, [x0]
trap_forever:
    mrs x0, ICC_HPPIR1_EL1 // read pending priority without acknowledging any IRQ
    b trap_forever
peer:
    mov x19, x0
    adr x0, started
wait_started:
    ldar x1, [x0]
    cbz x1, wait_started
    ldr x2, =WORK_ITERATIONS
    mov x1, #0
compute:
    add x1, x1, #1
    subs x2, x2, #1
    b.ne compute
    ldr x2, =WORK_ITERATIONS
    cmp x1, x2
    b.ne fail
    adr x0, finished
    add x0, x0, x19, lsl #CPU_SLOT_SHIFT
    mov x1, #1
    stlr x1, [x0]
    cmp x19, #1
    b.eq wait_peers
    mov w0, #2 // PSCI CPU_OFF32
    movk w0, #PSCI_FAST32, lsl #16
    smc #0
    b fail
wait_peers:
    adr x9, finished
    mov x19, #1
next_peer:
    add x0, x9, x19, lsl #CPU_SLOT_SHIFT
    ldar x1, [x0]
    cbz x1, next_peer
    add x19, x19, #1
    cmp x19, #CPU_COUNT
    b.ne next_peer
    mov x10, #UART_BASE
    emit 76 // ASCII L: native peer liveness alongside a permanently trapping CPU
    emit (48 + CPU_COUNT)
    emit 10
    off
fail:
    mov x10, #UART_BASE
    emit 70 // F: PSCI, arithmetic or CPU_OFF failure
    off
.section .bss,"aw",%nobits
.balign 64 // separate the start flag from the per-CPU finished flags
started: .space 8
.balign 64
finished: .space CPU_COUNT * 8
