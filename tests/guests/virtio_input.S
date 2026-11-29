#define SKOPJEMU_INPUT_DEMO 1
#include "virtio_gpu.S"

.equ KEYBOARD_BASE, 0x0a000800 // fifth virtio slot, SPI20 / INTID52
.equ POINTER_BASE, 0x0a000a00  // sixth virtio slot, SPI21 / INTID53
.equ KEYBOARD_RINGS, 0x40020000
.equ POINTER_RINGS, 0x40024000
.equ INPUT_AVAIL_OFFSET, 0x1000
.equ INPUT_USED_OFFSET, 0x2000
.equ INPUT_DATA_OFFSET, 0x3000
.equ INPUT_QUEUE_SIZE, 64
.equ INPUT_EVENT_BYTES, 8 // le16 type, le16 code, le32 value
.equ INPUT_QUEUE_MASK, INPUT_QUEUE_SIZE - 1
.equ INPUT_ID, 18
.equ EV_SYN, 0
.equ EV_KEY, 1
.equ EV_REL, 2
.equ EV_ABS, 3
.equ KEY_A, 30
.equ BTN_LEFT, 0x110
.equ REL_WHEEL, 8
.equ ABS_X, 0
.equ ABS_Y, 1
.equ PATCH_SIZE, 16 // visible square, in guest pixels
.equ NORMALIZED_BITS, 15 // absolute range [0,32767]

.section .text,"ax"
setup_inputs:
 // x24/x25 retain consumed keyboard/pointer sequence numbers. x28 saves the
 // outer return address; the setup helper is a leaf and preserves GPU state.
 mov x28, x30
 mov x24, #0
 mov x25, #0
 address x11, KEYBOARD_BASE
 address x12, KEYBOARD_RINGS
 bl setup_input_device
 address x11, POINTER_BASE
 address x12, POINTER_RINGS
 bl setup_input_device
 ret x28

setup_input_device:
 ldr w0, [x11, #DEVICE_ID]
 cmp w0, #INPUT_ID
 b.ne fail
 str wzr, [x11, #STATUS]
 mov w0, #3 // ACKNOWLEDGE | DRIVER
 str w0, [x11, #STATUS]
 mov w0, #1 // VERSION_1 is bit zero on feature page one
 str w0, [x11, #DRIVER_FEATURES_SEL]
 str w0, [x11, #DRIVER_FEATURES]
 mov w0, #11 // plus FEATURES_OK
 str w0, [x11, #STATUS]
 add x13, x12, #INPUT_AVAIL_OFFSET
 add x14, x12, #INPUT_USED_OFFSET
 add x15, x12, #INPUT_DATA_OFFSET
 str wzr, [x13]
 str wzr, [x14]
 mov w16, #0
1:
 add x17, x12, x16, lsl #4 // descriptor table: 16 bytes per independent chain
 add x18, x15, x16, lsl #3 // one 8-byte event buffer per descriptor
 str x18, [x17]
 mov w0, #INPUT_EVENT_BYTES
 str w0, [x17, #8]
 mov w0, #DESC_WRITE
 strh w0, [x17, #12]
 strh wzr, [x17, #14]
 add x18, x13, #4 // avail.ring follows flags/idx
 strh w16, [x18, x16, lsl #1]
 add w16, w16, #1
 cmp w16, #INPUT_QUEUE_SIZE
 b.lo 1b
 strh w16, [x13, #RING_INDEX]
 str w16, [x11, #QUEUE_NUM]
 str w12, [x11, #QUEUE_DESC_LOW]
 str w13, [x11, #QUEUE_AVAIL_LOW]
 str w14, [x11, #QUEUE_USED_LOW]
 mov w0, #1
 str w0, [x11, #QUEUE_READY]
 mov w0, #15 // plus DRIVER_OK; statusq is unused by this simple guest
 str w0, [x11, #STATUS]
 ret

read_input_event:
 // In: x11 MMIO, x12 ring base, w14 consumed count.
 // Out: w0 present, w14 advanced, w17 type, w18 code, w7 value.
 add x13, x12, #INPUT_USED_OFFSET
 ldrh w0, [x13, #RING_INDEX]
 cmp w0, w14
 b.eq 3f
 and w8, w14, #INPUT_QUEUE_MASK
 add x15, x13, #4
 add x15, x15, x8, lsl #3
 ldr w16, [x15] // used element descriptor ID
 cmp w16, #INPUT_QUEUE_SIZE
 b.hs fail
 ldr w0, [x15, #4]
 cmp w0, #INPUT_EVENT_BYTES
 b.ne fail
 dmb sy
 add x15, x12, #INPUT_DATA_OFFSET
 add x15, x15, x16, lsl #3
 ldrh w17, [x15]
 ldrh w18, [x15, #2]
 ldr w7, [x15, #4]
 add x13, x12, #INPUT_AVAIL_OFFSET
 add x15, x13, #4
 strh w16, [x15, x8, lsl #1]
 add w14, w14, #1
 and w14, w14, #0xffff // split queue sequence numbers wrap modulo 2^16
 add w0, w14, #INPUT_QUEUE_SIZE
 dmb sy
 strh w0, [x13, #RING_INDEX]
 str wzr, [x11, #QUEUE_NOTIFY]
 ldr w0, [x11, #INTERRUPT_STATUS]
 cmp w0, #1 // zero is legal when several used entries shared an earlier IRQ
 b.hi fail // configuration errors are not expected
 str w0, [x11, #INTERRUPT_ACK]
 mov w0, #1
 ret
3:
 mov w0, #0
 ret

poll_inputs:
 mov x28, x30
 address x11, KEYBOARD_BASE
 address x12, KEYBOARD_RINGS
 mov w14, w24
 bl read_input_event
 mov w24, w14
 cbz w0, pointer_input
 cmp w17, #EV_KEY
 b.ne pointer_input
 cmp w18, #KEY_A
 b.ne pointer_input
 cmp w7, #1 // paint on press, not release
 b.ne pointer_input
 mov w1, #0
 mov w2, #0
 address w0, 0x00ff00ff // BGRX magenta
 bl paint_patch
 emit 'K'
pointer_input:
 address x11, POINTER_BASE
 address x12, POINTER_RINGS
 mov w14, w25
 bl read_input_event
 mov w25, w14
 cbz w0, input_return
 cmp w17, #EV_ABS
 b.eq position_input
 cmp w17, #EV_REL
 b.eq wheel_input
 cmp w17, #EV_KEY
 b.ne input_return
 cmp w18, #BTN_LEFT
 b.ne input_return
 cmp w7, #1
 b.ne input_return
 adr x6, pointer_position
 ldp w1, w2, [x6]
 address w0, 0x00ffff00 // BGRX yellow
 bl paint_patch
 emit 'P'
 b input_return
position_input:
 cmp w18, #ABS_Y
 b.hi fail
 mov w1, #WIDTH
 cbz w18, 4f
 mov w1, #HEIGHT
4:
 mul w7, w7, w1
 lsr w7, w7, #NORMALIZED_BITS
 adr x6, pointer_position
 str w7, [x6, x18, lsl #2]
 b input_return
wheel_input:
 cmp w18, #REL_WHEEL // horizontal scroll is acknowledged without painting
 b.ne input_return
 mov w1, #(WIDTH - PATCH_SIZE)
 mov w2, #0
 address w0, 0x0000ffff // BGRX cyan
 bl paint_patch
 emit 'W'
input_return:
 ret x28

paint_patch:
 // Color w0, pixel x/y in w1/w2. Clamp the whole square within the resource.
 // x29 preserves this helper's link across GPU submissions; x28 is untouched.
 mov x29, x30
 mov w3, #(WIDTH - PATCH_SIZE)
 cmp w1, w3
 csel w1, w1, w3, lo
 mov w3, #(HEIGHT - PATCH_SIZE)
 cmp w2, w3
 csel w2, w2, w3, lo
 mov w3, #WIDTH
 madd w3, w2, w3, w1
 address x12, PIXELS
 add x12, x12, x3, lsl #2
 mov w13, #PATCH_SIZE
5:
 mov w14, #PATCH_SIZE
 mov x15, x12
6:
 str w0, [x15], #4
 subs w14, w14, #1
 b.ne 6b
 add x12, x12, #(WIDTH * 4)
 subs w13, w13, #1
 b.ne 5b
 command transfer, 56
 command flush, 48
 ret x29
.section .data,"aw"
.balign 4
pointer_position: .word 0, 0 // guest pixel x/y, updated from absolute axis reports
