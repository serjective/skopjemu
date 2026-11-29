.include "common.inc"
.equ GPU_BASE, 0x0a000600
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
.equ DESCRIPTORS, 0x40010000 // separate from the DTB and executable
.equ AVAILABLE, 0x40011000
.equ USED, 0x40012000
.equ RESPONSE, 0x40013000
.equ PIXELS, 0x40200000
.equ WIDTH, 320
.equ HEIGHT, 240
.equ PIXEL_BYTES, WIDTH * HEIGHT * 4
.equ QUEUE_SIZE, 8
.equ HEADER_BYTES, 24
.equ DISPLAY_REPLY_BYTES, HEADER_BYTES + 16 * 24
.equ FENCE, 0x11223344 // opaque identity echoed by each response
.equ DESC_NEXT, 1
.equ DESC_WRITE, 2
.equ RING_INDEX, 2
.equ UART_FLAGS, 0x18
.equ UART_RX_EMPTY, 1 << 4
.macro address reg, value
 movz \reg, #(\value & 0xffff)
 movk \reg, #((\value >> 16) & 0xffff), lsl #16
.endm
.macro command name, size, expected=0x1100, length=HEADER_BYTES
 adr x0, \name
 mov w1, #\size
 mov w2, #\expected
 mov w3, #\length
 bl submit
.endm
.macro header opcode
 .word \opcode, 1 // FLAG_FENCE
 .quad FENCE
 .word 0, 0 // no rendering context/ring, padding zero
.endm
.section .text.start,"ax"
.global _start
_start:
 uart_init
 address x9, GPU_BASE
 address x20, DESCRIPTORS
 address x21, AVAILABLE
 address x22, USED
 address x23, RESPONSE
 ldr w0, [x9, #DEVICE_ID]
 cmp w0, #16
 b.ne fail
setup:
 str wzr, [x9, #STATUS]
 str wzr, [x21]
 str wzr, [x22]
 mov x19, #0 // consumed/published ring sequence
 mov w0, #3 // ACKNOWLEDGE | DRIVER
 str w0, [x9, #STATUS]
 mov w0, #1 // feature page 1: VERSION_1 at bit 32
 str w0, [x9, #DRIVER_FEATURES_SEL]
 str w0, [x9, #DRIVER_FEATURES]
 mov w0, #11 // plus FEATURES_OK
 str w0, [x9, #STATUS]
 mov w0, #QUEUE_SIZE
 str w0, [x9, #QUEUE_NUM]
 str w20, [x9, #QUEUE_DESC_LOW]
 str w21, [x9, #QUEUE_AVAIL_LOW]
 str w22, [x9, #QUEUE_USED_LOW]
 mov w0, #1
 str w0, [x9, #QUEUE_READY]
 mov w0, #15 // plus DRIVER_OK
 str w0, [x9, #STATUS]
 command info, HEADER_BYTES, 0x1101, DISPLAY_REPLY_BYTES
 ldr w0, [x23, #32] // display 0 rectangle width
 cmp w0, #1024
 b.ne fail
 command create, 40
 command attach, 48
 address x12, PIXELS
 mov x13, #0 // row
row:
 mov x14, #0 // column
pixel:
 cmp x13, #(HEIGHT / 2)
 b.hs lower
 address w0, 0x00ff0000 // BGRX little-endian: red
 cmp x14, #(WIDTH / 2)
 b.lo store
 address w0, 0x0000ff00 // green
 b store
lower:
 address w0, 0x000000ff // blue
 cmp x14, #(WIDTH / 2)
 b.lo store
 address w0, 0x00ffffff // white
store:
 str w0, [x12], #4
 add x14, x14, #1
 cmp x14, #WIDTH
 b.lo pixel
 add x13, x13, #1
 cmp x13, #HEIGHT
 b.lo row
 command transfer, 56
 command scanout, 48
 command flush, 48
 emit 'G'
#ifdef SKOPJEMU_INPUT_DEMO
 bl setup_inputs
 emit 'I'
#endif
input:
#ifdef SKOPJEMU_INPUT_DEMO
 bl poll_inputs
#endif
 ldr w0, [x10, #UART_FLAGS]
 tbnz w0, #4, input // UARTFR.RXFE
 ldrb w0, [x10]
 cmp w0, #'q'
 b.eq done
 cmp w0, #'b'
 b.eq reboot
 cmp w0, #'d'
 b.eq setup
 cmp w0, #'u'
 b.ne input
 address x12, PIXELS
 address w0, 0x00ff00ff // magenta at top-left; all other pixels unchanged
 str w0, [x12]
 command transfer, 56
 command flush, 48
 emit 'U'
 b input
reboot:
 address w0, 0x84000009 // PSCI SYSTEM_RESET, standard fast SMC32 call
 smc #0
 b fail
done:
 off
submit:
 // x0 command, w1 size, w2 expected response, w3 expected used length.
 str x0, [x20]
 str w1, [x20, #8] // descriptor.len
 mov w4, #DESC_NEXT
 strh w4, [x20, #12]
 mov w4, #1
 strh w4, [x20, #14]
 str x23, [x20, #16]
 str w3, [x20, #24]
 mov w4, #DESC_WRITE
 strh w4, [x20, #28]
 and x4, x19, #(QUEUE_SIZE - 1)
 add x5, x21, #4 // avail.ring starts after flags/idx
 strh wzr, [x5, x4, lsl #1]
 dmb sy
 add x19, x19, #1
 strh w19, [x21, #RING_INDEX]
 str wzr, [x9, #QUEUE_NOTIFY]
wait_used:
 ldrh w5, [x22, #RING_INDEX]
 cmp w5, w19
 b.ne wait_used
 dmb sy
 ldr w5, [x23]
 cmp w5, w2
 b.ne fail
 ldr w5, [x23, #4]
 cmp w5, #1
 b.ne fail
 ldr x5, [x23, #8]
 address x6, FENCE
 cmp x5, x6
 b.ne fail
 add x6, x22, #8 // used.ring[slot].len after ring header and head ID
 add x6, x6, x4, lsl #3 // used elements are eight bytes
 ldr w5, [x6]
 cmp w5, w3
 b.ne fail
 ldr w5, [x9, #INTERRUPT_STATUS]
 cmp w5, #1
 b.ne fail
 str w5, [x9, #INTERRUPT_ACK]
 ret
fail:
 emit 'F'
 off
.section .rodata,"a"
.balign 8
info: header 0x100 // GET_DISPLAY_INFO
create:
 header 0x101 // RESOURCE_CREATE_2D
 .word 1, 2, WIDTH, HEIGHT // id=1, B8G8R8X8_UNORM
attach:
 header 0x106 // RESOURCE_ATTACH_BACKING
 .word 1, 1 // resource, one memory entry
 .quad PIXELS
 .word PIXEL_BYTES, 0
transfer:
 header 0x105 // TRANSFER_TO_HOST_2D
 .word 0, 0, WIDTH, HEIGHT
 .quad 0 // source offset in backing
 .word 1, 0
scanout:
 header 0x103 // SET_SCANOUT
 .word 0, 0, WIDTH, HEIGHT, 0, 1 // rectangle, scanout 0, resource 1
flush:
 header 0x104 // RESOURCE_FLUSH
 .word 0, 0, WIDTH, HEIGHT, 1, 0
