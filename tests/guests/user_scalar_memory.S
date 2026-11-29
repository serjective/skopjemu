// Independent S/D memory fixture: arithmetic and its actual FP loads/stores
// share the loop. Addressing cases use distinct offsets in a writable page.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, buffer
    add x10, x10, :lo12:buffer
    fmov d0, #1.0
    fmov d1, #1.0
    str d0, [x10]
    mov x11, #1000
loop:
    ldr d0, [x10]
    fadd d0, d0, d1
    str d0, [x10]
    subs x11, x11, #1
    b.ne loop
    fcvtzu x0, d0
    cmp x0, #1001
    b.ne failed

    // Memory transfers preserve signaling NaN bits even with FPCR.DN/FZ.
    msr fpsr, xzr
    mov x9, #((1 << 24) | (1 << 25))
    msr fpcr, x9
    ldr x0, =0x7ff0000000000042 // IEEE binary64 signaling NaN payload
    fmov d31, x0
    ldr x9, [x10, #32] // warm R/W cache so the following FP store is native
    str d31, [x10, #32]
    ldr d31, [x10, #32]
    fmov x9, d31
    cmp x9, x0
    b.ne failed
    mov x9, #-1
    str x9, [x10, #40]
    mov x0, #0x7f800000
    add x0, x0, #0x42 // IEEE binary32 signaling NaN payload
    fmov d31, x0
    ldr w9, [x10, #40] // warm after the FMOV helper boundary
    str s31, [x10, #40]
    ldr x9, [x10, #40]
    ldr x12, =0xffffffff7f800042 // STR S preserves the following four bytes
    cmp x9, x12
    b.ne failed
    movi v31.16b, #0xff
    ldr s30, [x10, #40] // refill after MOVI; the dirty V31 load must be native
    ldr s31, [x10, #40]
    fmov x9, d31
    cmp x9, x0
    b.ne failed
    umov x9, v31.d[1] // scalar load clears the rest of V31
    cbnz x9, failed

    add x0, x10, #64
    str d1, [x0, #8]!
    ldr d0, [x0], #8 // X0 and D0 are different banks; overlap is valid
    add x9, x10, #80
    cmp x0, x9
    b.ne failed
    fcmp d0, d1
    b.ne failed
    mov w3, #16
    str d1, [x10, w3, uxtw #3]
    ldr d2, [x10, x3, lsl #3]
    fcmp d2, d1
    b.ne failed
    add x12, x10, #144
    mov w3, #-16
    ldr d3, [x12, w3, sxtw]
    fcmp d3, d1
    b.ne failed
    mov x3, #-2
    ldr d4, [x12, x3, sxtx #3]
    fcmp d4, d1
    b.ne failed
    fmov s5, #2.0
    mov w3, #40
    str s5, [x10, w3, uxtw #2]
    ldr s6, [x10, w3, uxtw #2]
    fcmp s6, s5
    b.ne failed
    stur d1, [x10, #193] // unaligned Normal user RAM
    ldur d4, [x10, #193]
    fcmp d4, d1
    b.ne failed
    stur s5, [x10, #203]
    ldur s6, [x10, #203]
    fcmp s6, s5
    b.ne failed
    sub sp, sp, #32
    str d1, [sp, #8]
    ldr d8, [sp, #8]
    add sp, sp, #32
    fcmp d8, d1
    b.ne failed
    ldr s7, literal_single
    ldr d9, literal_double
    fmov w9, s7
    ldr x12, =0x7fc00042
    cmp x9, x12
    b.ne failed
    fmov x9, d9
    ldr x12, =0x7ff0000000000042
    cmp x9, x12
    b.ne failed
    mrs x9, fpsr
    cbnz x9, failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.balign 8
literal_double: .quad 0x7ff0000000000042 // signaling NaN, load is not arithmetic
literal_single: .word 0x7fc00042 // quiet NaN with explicit payload
.bss
.balign 4096
buffer: .skip 4096
