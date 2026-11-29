.include "common.inc"
.equ GICD_BASE, 0x08000000
.equ GICR_BASE, 0x080a0000
.equ GICR_STRIDE_SHIFT, 17 // 128 KiB per redistributor
.equ GICR_SGI_FRAME, 0x10000
.equ GICR_WAKER, 0x14
.equ GICR_SLEEP_BITS, ((1 << 1) | (1 << 2)) // ProcessorSleep and ChildrenAsleep
.equ SGI_ID, 2
.equ PSCI_SERVICE, 0x8400 // SMC32 standard fast-call high half
.equ PSCI_SERVICE64, 0xc400 // SMC64 standard fast-call high half
.equ RESTART_COOKIE, 67 // independent context value expected after CPU0 restarts
.section .text.start,"ax"
.global _start
_start:
 uart_init
 mov x9, #GICD_BASE
 mov w0, #2 // GICD_CTLR.EnableGrp1; DS/ARE are fixed
 str w0, [x9]
 mov x20, #1 // secondary logical CPU index
 mov x21, #0 // cycle zero; repeat CPU_ON after every CPU_OFF
start_cycle:
 mov x20, #1
start_next:
 mov w0, #3 // PSCI CPU_ON64(target, entry, context)
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, x20
 adr x2, secondary
 mov x3, x20 // context must arrive in X0 unchanged
 smc #0
 cbnz x0, fail
 // The second request must report ALREADY_ON, never reset the running PE.
 mov w0, #3
 movk w0, #PSCI_SERVICE64, lsl #16
 smc #0
 cmn x0, #4 // PSCI ALREADY_ON = -4
 b.ne fail
 add x20, x20, #1
 cmp x20, #CPU_COUNT
 b.ne start_next
 // Each secondary enables its own SGI bank, then publishes readiness.
wait_ready:
 adr x9, ready
 mov x20, #1
check_ready:
 ldr x0, [x9, x20, lsl #3]
 cbz x0, wait_ready
 add x20, x20, #1
 cmp x20, #CPU_COUNT
 b.ne check_ready
 mov x0, #((1 << CPU_COUNT) - 2) // TargetList bits 1..N-1, excluding CPU0
 movk x0, #(SGI_ID << 8), lsl #16 // SGI1R.INTID[27:24]
 msr ICC_SGI1R_EL1, x0
 mov x20, #1
wait_off:
 mov w0, #4 // PSCI AFFINITY_INFO64(target, lowest_affinity_level=0)
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, x20
 mov x2, #0
 smc #0
 cbz x0, wait_off
 cmp x0, #1 // OFF, not an error or pending state
 b.ne fail
 mov x9, #GICR_BASE
 add x9, x9, x20, lsl #GICR_STRIDE_SHIFT
 ldr w0, [x9, #GICR_WAKER]
 and w0, w0, #GICR_SLEEP_BITS
 cmp w0, #GICR_SLEEP_BITS // platform power-off completed the GIC sleep handshake
 b.ne fail
 adr x9, ready
 str xzr, [x9, x20, lsl #3]
 adr x9, delivered
 ldr x0, [x9, x20, lsl #3]
 add x1, x21, #1
 cmp x0, x1 // exactly one interrupt per online cycle
 b.ne fail
 add x20, x20, #1
 cmp x20, #CPU_COUNT
 b.ne wait_off
 add x21, x21, #1
 cmp x21, #2
 b.ne start_cycle
 // Also exercise a batch with CPU0 offline: the machine coordinator must wait
 // for secondary exits without relying on its locally owned primary to run.
 mov w0, #3 // CPU_ON64 for a secondary that will restart CPU0
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, #1
 adr x2, restart_primary
 mov x3, #0
 smc #0
 cbnz x0, fail
 mov w0, #2 // CPU_OFF32 for the primary; only CPU1 remains online
 movk w0, #PSCI_SERVICE, lsl #16
 smc #0
 b fail
primary_restarted:
 mov x10, #0x09000000 // initialize the restarted primary's PL011 register pointer
 cmp x0, #RESTART_COOKIE
 b.ne fail
wait_restarter_off:
 mov w0, #4 // AFFINITY_INFO64 for CPU1, level0
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, #1
 mov x2, #0
 smc #0
 cbz x0, wait_restarter_off
 cmp x0, #1 // CPU1 has completed its final CPU_OFF
 b.ne fail
 emit 83 // ASCII S
 emit (48 + CPU_COUNT)
 emit 10
 off

restart_primary:
 mov w0, #4 // wait for the CPU0 OFF transition before attempting CPU_ON
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, #0
 mov x2, #0
 smc #0
 cbz x0, restart_primary
 cmp x0, #1
 b.ne fail
 mov w0, #3 // CPU_ON64(0, primary_restarted, RESTART_COOKIE)
 movk w0, #PSCI_SERVICE64, lsl #16
 mov x1, #0
 adr x2, primary_restarted
 mov x3, #RESTART_COOKIE
 smc #0
 cbnz x0, fail
 mov w0, #2 // CPU_OFF32
 movk w0, #PSCI_SERVICE, lsl #16
 smc #0
 b fail

secondary:
 // Each secondary has an independent 4 KiB stack in the fixture's BSS.
 mrs x20, MPIDR_EL1
 and x20, x20, #255 // Aff0; RES1 and other affinity levels are not CPU indices
 cmp x20, x0
 b.ne fail
 adr x9, stacks
 add x9, x9, x20, lsl #12
 mov sp, x9
 mov x10, #0x09000000 // shared PL011 used only by failure diagnostics
 mov x9, #GICR_BASE
 add x9, x9, x20, lsl #GICR_STRIDE_SHIFT
 // CPU_ON must complete the platform wake handshake before entering this code.
 // Do not repair WAKER here: doing so hid the Windows secondary-IPI boot stall.
 ldr w0, [x9, #GICR_WAKER]
 tst w0, #GICR_SLEEP_BITS
 b.ne fail
 add x9, x9, #GICR_SGI_FRAME
 mov w0, #(1 << SGI_ID)
 str w0, [x9, #0x80] // IGROUPR0: SGI2 is nonsecure Group1
 str w0, [x9, #0x100] // ISENABLER0
 mov x0, #255
 msr ICC_PMR_EL1, x0
 mov x0, #1
 msr ICC_IGRPEN1_EL1, x0
 adr x0, vectors
 msr VBAR_EL1, x0
 adr x9, ready
 mov x0, #1
 str x0, [x9, x20, lsl #3]
 dsb ish // publish setup before primary observes readiness
 msr DAIFClr, #2
secondary_wait:
 wfi
 b secondary_wait
handler:
 mrs x0, ICC_IAR1_EL1
 cmp x0, #SGI_ID
 b.ne fail
 msr ICC_EOIR1_EL1, x0
 adr x9, delivered
 ldr x0, [x9, x20, lsl #3]
 add x0, x0, #1
 str x0, [x9, x20, lsl #3]
 dsb ish
 mov w0, #2 // CPU_OFF must not return
 movk w0, #PSCI_SERVICE, lsl #16
 smc #0
fail:
 mov x10, #0x09000000
 emit 70 // ASCII F
 off
.balign 2048
vectors:
 .space 0x280 // current EL, SPx, IRQ vector
 b handler
 .space 0x800 - 0x284
.section .bss,"aw",%nobits
.balign 4096
stacks:
 .space 4 * 4096
ready:
 .space 4 * 8 // one 64-bit flag per CPU
delivered:
 .space 4 * 8
