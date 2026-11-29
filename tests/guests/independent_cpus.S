// CPU0 traps on a UART read; CPU1 publishes progress without any exit. The host
// deliberately withholds CPU0's completion and verifies CPU1 keeps executing.
.equ RAM_BASE, 0x40000000
.equ MAILBOX, RAM_BASE + 0x10000 // above DTB reservation, below loaded code
.equ UART_BASE, 0x09000000
.equ DESCRIPTOR_BLOCK, 1 // L1 valid block, [1:0]=01
.equ DESCRIPTOR_AF, (1 << 10)
.equ DESCRIPTOR_INNER_SHAREABLE, (3 << 8) // SH[9:8]=11
.equ DESCRIPTOR_DEVICE_INDEX, (1 << 2) // AttrIndx=1: MAIR byte1 Device-nGnRnE
.equ TCR_39_BIT, 25 // T0SZ: 64-25 VA bits, 4-KiB root at L1
.equ TCR_WBWA, ((1 << 8) | (1 << 10)) // IRGN0/ORGN0 write-back write-allocate
.equ TCR_INNER_SHAREABLE, (3 << 12)
.equ TCR_DISABLE_TTBR1, (1 << 23)
.equ TCR_IPS_40_BIT, (2 << 32)
.equ SCTLR_ENABLE, ((1 << 0) | (1 << 2) | (1 << 12)) // M/C/I
.section .text.start,"ax"
.global _start
_start:
    // Immutable fixture tables avoid a table-initialization race between owners.
    adrp x9, table
    msr TTBR0_EL1, x9
    mov x10, #0xff // MAIR Attr0 Normal WB/WB; Attr1 Device-nGnRnE (zero)
    msr MAIR_EL1, x10
    ldr x10, =(TCR_39_BIT | TCR_WBWA | TCR_INNER_SHAREABLE | TCR_DISABLE_TTBR1 | TCR_IPS_40_BIT)
    msr TCR_EL1, x10
    dsb ish
    isb
    mrs x10, SCTLR_EL1
    ldr x11, =SCTLR_ENABLE
    orr x10, x10, x11
    msr SCTLR_EL1, x10
    isb
    ldr x20, =MAILBOX
    cbnz x0, peer
    ldr x21, =UART_BASE
    add x22, x20, #8 // host observes the last completed UART read value
request:
    ldr w0, [x21]
    stlr x0, [x22]
    b request
peer:
    mov x1, #0
progress:
    add x1, x1, #1
    stlr x1, [x20] // aligned publication, no trapped instructions in this loop
    b progress
.data
.balign 4096
table:
    .xword DESCRIPTOR_BLOCK | DESCRIPTOR_AF | DESCRIPTOR_DEVICE_INDEX
    .xword RAM_BASE | DESCRIPTOR_BLOCK | DESCRIPTOR_AF | DESCRIPTOR_INNER_SHAREABLE
    .zero 4096 - 16 // remaining L1 descriptors invalid
