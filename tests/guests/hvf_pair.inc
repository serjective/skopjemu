// Independent HVF paired-MMIO acceptance. Each CPU owns a redistributor bank.
// Exercise physical, TTBR0, and upper-half TTBR1 code/data addresses; compare
// device results against scalar accesses and fixed byte patterns.
.include "common.inc"
.equ GICR_BASE, 0x080a0000
.equ GICR_STRIDE_SHIFT, 17 // 128 KiB per redistributor
.equ GICR_PRIORITY, 0x10400 // SGI frame + IPRIORITYR0
.equ UART_FR, 0x18
.equ UART_RX_EMPTY, (1 << 4)
.equ HIGH_ALIAS, 0xffffff8000000000 // first VA in a 39-bit TTBR1 region
.equ SCTLR_ENABLED, 0x30d00801 // baseline RES1 + M; little endian
.equ TCR_39BIT, 0x580193519 // T0SZ/T1SZ=25; TG0=0/TG1=2; IPS=5, WBWA inner-shareable TTBR0
.equ BLOCK_AF, 0x401 // valid L1 block, AF set
.equ BLOCK_NORMAL, 0x405 // AF + AttrIndx=1 (MAIR byte1=0xff)
.section .text.start,"ax"
.global _start
_start:
    uart_init
    mov x19, #0 // primary affinity
    bl check_pairs
    adr x0, tables
    mov x1, #BLOCK_AF
    str x1, [x0] // identity low 1 GiB as device memory
    mov x1, #0x40000000
    add x1, x1, #BLOCK_NORMAL // flags occupy the otherwise zero block-offset bits
    str x1, [x0, #8] // identity RAM as executable normal memory
    dsb sy
    bl enable_mmu
    bl check_pairs // TTBR0 instruction fetch, physical-valued device VA
    adr x0, high_primary
    mov x1, #HIGH_ALIAS
    orr x0, x0, x1
    br x0
high_primary:
    bl check_pairs // TTBR1 instruction fetch and device alias
    mov x20, #1
start_secondary:
    cmp x20, #CPU_COUNT
    b.hs all_done
    mov x1, x20
    adr x2, secondary
    mov x4, #HIGH_ALIAS
    bic x2, x2, x4 // PSCI entry is a physical address, not the current code VA
    mov x3, x20
    mov w0, #3
    movk w0, #0xc400, lsl #16 // PSCI CPU_ON, SMC64
    smc #0
    cbnz x0, fail
    add x20, x20, #1
    b start_secondary
all_done:
    adr x21, finished
    mov x20, #1
wait_secondary:
    cmp x20, #CPU_COUNT
    b.hs ready
    ldr x0, [x21, x20, lsl #3]
    cbz x0, wait_secondary
    cmp x0, #1
    b.ne fail
    add x20, x20, #1
    b wait_secondary
ready:
    uart_init
    emit 80 // P
    emit 10
input:
    ldr w0, [x10, #UART_FR]
    tst w0, #UART_RX_EMPTY
    b.ne input
    ldr w0, [x10]
    cmp w0, #114 // r: repeat through whole-machine PSCI reset
    b.eq reset
    cmp w0, #113 // q: stop
    b.ne input
    off
reset:
    mov w0, #9
    movk w0, #0x8400, lsl #16 // PSCI SYSTEM_RESET
    smc #0
    b fail
secondary:
    mov x19, x0
    bl check_pairs
    bl enable_mmu
    adr x0, high_secondary
    mov x1, #HIGH_ALIAS
    orr x0, x0, x1
    br x0
high_secondary:
    bl check_pairs
    adr x0, finished
    mov x1, #1
    str x1, [x0, x19, lsl #3]
    mov w0, #2
    movk w0, #0x8400, lsl #16 // PSCI CPU_OFF
    smc #0
    b fail
enable_mmu:
    adr x0, tables
    msr ttbr0_el1, x0
    msr ttbr1_el1, x0
    mov x0, #0xff00 // MAIR Attr0=device-nGnRnE; Attr1=normal WB
    msr mair_el1, x0
    ldr x0, =TCR_39BIT
    msr tcr_el1, x0
    isb
    ldr x0, =SCTLR_ENABLED
    msr sctlr_el1, x0
    isb
    ret
check_pairs:
    ldr x11, =GICR_BASE + GICR_PRIORITY
    add x11, x11, x19, lsl #GICR_STRIDE_SHIFT
    adr x0, check_pairs
    tbnz x0, #63, use_high_device
    b begin_pairs
use_high_device:
    mov x0, #HIGH_ALIAS
    orr x11, x11, x0
begin_pairs:
    // Every byte is a multiple of 8 so comparisons hold with 5/8 priority bits.
    mov w2, #0x3820
    movk w2, #0x7860, lsl #16
    add w2, w2, w19, lsl #3 // owner-specific low byte
    mov w3, #0xb8a0
    movk w3, #0xf8e0, lsl #16
    stp w2, w3, [x11]
    ldr w4, [x11]
    ldr w5, [x11, #4]
    cmp w4, w2
    b.ne fail
    cmp w5, w3
    b.ne fail
    mov x4, #-1
    mov x5, #-1
    ldp w4, w5, [x11]
    cmp x4, x2 // upper 32 bits must be zero
    b.ne fail
    cmp x5, x3
    b.ne fail
    orr x6, x2, x3, lsl #32
    ror x7, x6, #32
    add x12, x11, #16
    stp x6, x7, [x12, #-16]! // negative pre-index
    cmp x12, x11
    b.ne fail
    ldp x8, x9, [x12], #16 // post-index
    cmp x8, x6
    b.ne fail
    cmp x9, x7
    b.ne fail
    add x0, x11, #16
    cmp x12, x0
    b.ne fail
    mov sp, x11
    ldp xzr, x9, [sp], #16 // ZR discards first value; SP_EL1 writeback
    mov x12, sp
    cmp x12, x0
    b.ne fail
    cmp x9, x7
    b.ne fail
    msr sp_el0, x11
    msr spsel, #0
    ldp x8, xzr, [sp], #16 // EL1t must update SP_EL0, not SP_EL1
    mov x12, sp
    msr spsel, #1
    cmp x12, x0
    b.ne fail
    cmp x8, x6
    b.ne fail
    stp xzr, xzr, [x11] // repeated ZR sources are valid stores
    ldp x8, x9, [x11]
    orr x8, x8, x9
    cbnz x8, fail
    ret
fail:
    uart_init
    emit 70 // F
    emit 10
    off
.ltorg
.section .bss,"aw",%nobits
.balign 4096
tables: .skip 4096
finished: .skip 8 * CPU_COUNT
