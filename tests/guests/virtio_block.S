.include "common.inc"
.equ VIRTIO_BASE, 0x0a000000
.equ FEATURES, 0x010
.equ FEATURES_SEL, 0x014
.equ DRIVER_FEATURES, 0x020
.equ DRIVER_FEATURES_SEL, 0x024
.equ QUEUE_SEL, 0x030
.equ QUEUE_NUM, 0x038
.equ QUEUE_READY, 0x044
.equ QUEUE_NOTIFY, 0x050
.equ INTERRUPT_STATUS, 0x060
.equ INTERRUPT_ACK, 0x064
.equ STATUS, 0x070
.equ QUEUE_DESC_LOW, 0x080
.equ QUEUE_AVAIL_LOW, 0x090
.equ QUEUE_USED_LOW, 0x0a0
.equ DESC_NEXT, 1
.equ DESC_WRITE, 2
.equ BLK_RO, (1 << 5)
.equ BLK_FLUSH, (1 << 9)
.equ RAM_BASE, 0x40000000
// Keep queue metadata and DMA buffers disjoint from code and DTB.
.equ DESCRIPTORS, RAM_BASE + 0x10000
.equ AVAILABLE, RAM_BASE + 0x11000
.equ USED, RAM_BASE + 0x12000
.equ HEADER, RAM_BASE + 0x13000
.equ PAYLOAD, RAM_BASE + 0x14000
.equ RESULT, RAM_BASE + 0x15000
.macro address reg, value
 movz \reg, #(\value & 0xffff)
 movk \reg, #((\value >> 16) & 0xffff), lsl #16
.endm
.section .text.start,"ax"
.global _start
_start:
 uart_init
 mov x9, #VIRTIO_BASE
 str wzr, [x9, #STATUS]
 mov w0, #1 // ACKNOWLEDGE
 str w0, [x9, #STATUS]
 mov w0, #3 // ACKNOWLEDGE | DRIVER
 str w0, [x9, #STATUS]
 str wzr, [x9, #FEATURES_SEL]
 ldr w19, [x9, #FEATURES]
 and w19, w19, #BLK_RO
 str wzr, [x9, #DRIVER_FEATURES_SEL]
 mov w0, #BLK_FLUSH
 orr w0, w0, w19
 str w0, [x9, #DRIVER_FEATURES]
 mov w0, #1
 str w0, [x9, #DRIVER_FEATURES_SEL]
 str w0, [x9, #DRIVER_FEATURES] // VERSION_1, feature bit 32
 mov w0, #11 // ACKNOWLEDGE | DRIVER | FEATURES_OK
 str w0, [x9, #STATUS]
 ldr w1, [x9, #STATUS]
 cmp w1, w0
 b.ne fail
 str wzr, [x9, #QUEUE_SEL]
 mov w0, #8
 str w0, [x9, #QUEUE_NUM]
 address x20, DESCRIPTORS
 address x21, AVAILABLE
 address x22, USED
 address x23, HEADER
 address x24, PAYLOAD
 address x25, RESULT
 str w20, [x9, #QUEUE_DESC_LOW]
 str w21, [x9, #QUEUE_AVAIL_LOW]
 str w22, [x9, #QUEUE_USED_LOW]
 mov w0, #1
 str w0, [x9, #QUEUE_READY]
 mov w0, #15 // previous flags plus DRIVER_OK
 str w0, [x9, #STATUS]
 // Three direct descriptors: header (readable), data (writable), status.
 str x23, [x20]
 mov w0, #16
 str w0, [x20, #8]
 mov w0, #DESC_NEXT
 strh w0, [x20, #12]
 mov w0, #1
 strh w0, [x20, #14]
 str x24, [x20, #16]
 mov w0, #512
 str w0, [x20, #24]
 mov w0, #(DESC_NEXT | DESC_WRITE)
 strh w0, [x20, #28]
 mov w0, #2
 strh w0, [x20, #30]
 str x25, [x20, #32]
 mov w0, #1
 str w0, [x20, #40]
 mov w0, #DESC_WRITE
 strh w0, [x20, #44]
 mov x26, #0 // available/used index; every ring entry uses descriptor head 0
 str xzr, [x23] // IN=0, reserved=0
 str xzr, [x23, #8] // sector 0
 bl submit
 cbnz w0, fail
 ldr w0, [x24]
 address w1, 0x54534554 // little-endian ASCII TEST fixture marker
 cmp w0, w1
 b.ne fail
 mov w0, #1 // OUT; sector 1 gets a copy of sector 0
 str w0, [x23]
 str x0, [x23, #8]
 mov w0, #DESC_NEXT // device-readable payload for OUT
 strh w0, [x20, #28]
 bl submit
 cmp w19, #0
 cset w1, ne // RO expects IOERR=1, writable expects OK=0
 cmp w0, w1
 b.ne fail
 mov w0, #4 // FLUSH, no data, unused sector must be zero
 str w0, [x23]
 str xzr, [x23, #8]
 mov w0, #2 // header.next skips payload descriptor
 strh w0, [x20, #14]
 bl submit
 cbnz w0, fail
 str wzr, [x9, #STATUS]
 ldr w0, [x9, #QUEUE_READY]
 cbnz w0, fail
 ldr w0, [x9, #INTERRUPT_STATUS]
 cbnz w0, fail
 emit 'V'
 emit 'B'
 emit 10
 off
submit:
 mov w0, #255 // poison status until completion
 strb w0, [x25]
 add x26, x26, #1
 dmb sy // publish descriptors before avail.idx, then notify
 strh w26, [x21, #2]
 dmb sy
 str wzr, [x9, #QUEUE_NOTIFY]
wait_used:
 ldrh w0, [x22, #2]
 cmp w0, w26
 b.ne wait_used
 dmb sy // completion precedes payload/status reads
 ldr w0, [x9, #INTERRUPT_STATUS]
 cmp w0, #1 // used-buffer interrupt
 b.ne fail
 str w0, [x9, #INTERRUPT_ACK]
 ldrb w0, [x25]
 ret
fail:
 emit 'F'
 off
