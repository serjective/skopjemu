.include "common.inc"
.equ RNG_BASE, 0x0a000400 // third fixed MMIO slot
.equ DEVICE_ID, 0x008
.equ DRIVER_FEATURES, 0x020
.equ DRIVER_FEATURES_SEL, 0x024
.equ QUEUE_NUM, 0x038
.equ QUEUE_READY, 0x044
.equ QUEUE_NOTIFY, 0x050
.equ INTERRUPT_STATUS, 0x060
.equ INTERRUPT_ACK, 0x064
.equ STATUS, 0x070
.equ QUEUE_DESC_LOW, 0x080
.equ QUEUE_AVAIL_LOW, 0x090
.equ QUEUE_USED_LOW, 0x0a0
.equ DESC_BYTES, 16 // addr:u64, length:u32, flags:u16, next:u16
.equ DESC_LENGTH, 8
.equ DESC_FLAGS, 12
.equ DESC_NEXT_INDEX, 14
.equ DESC_NEXT, 1
.equ DESC_WRITE, 2
.equ RING_INDEX, 2 // flags:u16 precedes idx:u16
.equ USED_LENGTH, 8 // flags/idx (4), head ID (4), then length
.equ RAM_BASE, 0x40000000
// Disjoint pages below the ELF entry, above the 64 KiB DTB reservation.
.equ DESCRIPTORS, RAM_BASE + 0x10000
.equ AVAILABLE, RAM_BASE + 0x11000
.equ USED, RAM_BASE + 0x12000
.equ FIRST, RAM_BASE + 0x13000
.equ SECOND, RAM_BASE + 0x14000
.equ FIRST_BYTES, 17 // deliberately split at an odd byte boundary
.equ REQUEST_BYTES, 512
.equ EXPECTED_BYTES, 256 // independent expectation of per-checkpoint host bound
.equ SECOND_WRITTEN, EXPECTED_BYTES - FIRST_BYTES
.equ POISON, 0xa5 // sentinels immediately after each initialized region
.macro address reg, value
 movz \reg, #(\value & 0xffff)
 movk \reg, #((\value >> 16) & 0xffff), lsl #16
.endm
.section .text.start,"ax"
.global _start
_start:
 uart_init
 address x9, RNG_BASE
 ldr w0, [x9, #DEVICE_ID]
 cmp w0, #4 // entropy device
 b.ne fail
 address x20, DESCRIPTORS
 address x21, AVAILABLE
 address x22, USED
 address x23, FIRST
 address x24, SECOND
 mov x19, #2 // two rounds, resetting transport between them
 emit 'R'
round:
 str wzr, [x9, #STATUS]
 ldr w0, [x9, #QUEUE_READY]
 cbnz w0, fail
 ldr w0, [x9, #INTERRUPT_STATUS]
 cbnz w0, fail
 str wzr, [x21] // driver initializes available flags/index
 str wzr, [x22] // and used flags/index for each new queue
 mov w0, #3 // ACKNOWLEDGE | DRIVER
 str w0, [x9, #STATUS]
 mov w0, #1 // page 1, VERSION_1 at bit 32; no device-specific features
 str w0, [x9, #DRIVER_FEATURES_SEL]
 str w0, [x9, #DRIVER_FEATURES]
 mov w0, #11 // plus FEATURES_OK
 str w0, [x9, #STATUS]
 ldr w1, [x9, #STATUS]
 cmp w0, w1
 b.ne fail
 mov w0, #8 // power-of-two queue size
 str w0, [x9, #QUEUE_NUM]
 str w20, [x9, #QUEUE_DESC_LOW]
 str w21, [x9, #QUEUE_AVAIL_LOW]
 str w22, [x9, #QUEUE_USED_LOW]
 mov w0, #1
 str w0, [x9, #QUEUE_READY]
 mov w0, #15 // plus DRIVER_OK
 str w0, [x9, #STATUS]
 str x23, [x20]
 mov w0, #FIRST_BYTES
 str w0, [x20, #DESC_LENGTH]
 mov w0, #(DESC_NEXT | DESC_WRITE)
 strh w0, [x20, #DESC_FLAGS]
 mov w0, #1
 strh w0, [x20, #DESC_NEXT_INDEX]
 str x24, [x20, #DESC_BYTES]
 mov w0, #(REQUEST_BYTES - FIRST_BYTES)
 str w0, [x20, #(DESC_BYTES + DESC_LENGTH)]
 mov w0, #DESC_WRITE
 strh w0, [x20, #(DESC_BYTES + DESC_FLAGS)]
 mov w0, #POISON
 strb w0, [x23, #FIRST_BYTES]
 strb w0, [x24, #SECOND_WRITTEN]
 dmb sy // descriptor contents precede publication of avail.idx
 mov w0, #1 // ring[0] remains zero, selecting descriptor head 0
 strh w0, [x21, #RING_INDEX]
 dmb sy
 str wzr, [x9, #QUEUE_NOTIFY]
wait_used:
 ldrh w0, [x22, #RING_INDEX]
 cmp w0, #1
 b.ne wait_used
 dmb sy // observe DMA only after used.idx
 ldr w0, [x22, #USED_LENGTH]
 cmp w0, #EXPECTED_BYTES
 b.ne fail
 ldr w0, [x9, #INTERRUPT_STATUS]
 cmp w0, #1 // used-buffer IRQ only
 b.ne fail
 str w0, [x9, #INTERRUPT_ACK]
 ldrb w0, [x23, #FIRST_BYTES]
 cmp w0, #POISON
 b.ne fail
 ldrb w0, [x24, #SECOND_WRITTEN]
 cmp w0, #POISON
 b.ne fail
 mov x11, x23
 mov x12, #FIRST_BYTES
 bl output
 mov x11, x24
 mov x12, #SECOND_WRITTEN
 bl output
 sub x19, x19, #1
 cbnz x19, round
 emit 'O'
 emit 'K'
 emit 10
 off
output:
 ldrb w0, [x11]
 strb w0, [x10] // byte-transparent serial, including NUL/control bytes
 add x11, x11, #1
 sub x12, x12, #1
 cbnz x12, output
 ret
fail:
 emit 'F'
 off
