// Independent full-width expectations. Distinct upper/lower halves expose
// accidental scalar zeroing, swapped halves and reuse of the wrong spill.
.macro check_q number, low, high
    umov x9, v\number\().d[0]
    cmp x9, \low
    b.ne failed
    umov x9, v\number\().d[1]
    cmp x9, \high
    b.ne failed
.endm
.section .text.start,"ax"
.global _start
_start:
    adrp x10, buffer
    add x10, x10, :lo12:buffer
    ldr x0, =0x7ff0000000000042 // binary64 signaling NaN, preserved as bits
    ldr x1, =0x8877665544332211
    ldr x2, =0xfff0000000000089
    ldr x3, =0x123456789abcdef0
    stp x0, x1, [x10]
    stp x2, x3, [x10, #16]
    mov x9, #((1 << 24) | (1 << 25)) // FPCR.FZ/DN must not alter transfers
    msr fpcr, x9
    msr fpsr, xzr
    mov x11, #1000
loop:
    ldp q0, q7, [x10]
    stp q0, q7, [x10, #32]
    ldr q31, [x10, #32]
    str q31, [x10, #64]
    subs x11, x11, #1
    b.ne loop
    check_q 0, x0, x1
    check_q 7, x2, x3
    check_q 31, x0, x1
    ldp x4, x5, [x10, #48]
    cmp x4, x2
    b.ne failed
    cmp x5, x3
    b.ne failed

    // Offset, unscaled, pre/post-index, and extended/scaled register offsets.
    add x4, x10, #128
    ldr x9, [x4]
    stur q31, [x4, #-16]
    ldur q7, [x4, #-16]
    str q7, [x4], #16
    ldr q0, [x4, #-16]!
    add x9, x10, #128
    cmp x4, x9
    b.ne failed
    check_q 0, x0, x1
    mov x5, #1
    ldr x9, [x4]
    str q0, [x4, x5, lsl #4] // Q scales the register index by sixteen
    ldr q7, [x4, w5, uxtw #4]
    add x4, x4, #32
    mov w5, #-1
    ldr q31, [x4, w5, sxtw #4]
    check_q 7, x0, x1
    check_q 31, x0, x1

    // GPR/FP indices are separate banks. Duplicate stores are valid, and a
    // Q pair requires sixteen-byte alignment, not thirty-two-byte alignment.
    add x7, x10, #256
    ldr x9, [x7]
    stp q31, q31, [x7, #-16]!
    ldp q7, q0, [x7], #32
    add x9, x10, #272
    cmp x7, x9
    b.ne failed
    check_q 7, x0, x1
    check_q 0, x0, x1
    ldr x9, [x7]
    stnp q0, q7, [x7]
    ldnp q30, q31, [x7]
    check_q 30, x0, x1
    check_q 31, x0, x1

    sub sp, sp, #64
    ldr x9, [sp]
    stp q30, q31, [sp, #16]!
    ldp q0, q7, [sp], #-16
    add sp, sp, #64
    check_q 0, x0, x1
    check_q 7, x0, x1

    // Literal addressing uses PC, independent of the register-base forms.
    ldr q31, literal
    check_q 31, x2, x3
    // A successful cross-page pair remains on the complete-transfer helper.
    add x4, x10, #4096
    sub x4, x4, #16
    stp q0, q31, [x4]
    ldp q7, q30, [x4]
    check_q 7, x0, x1
    check_q 30, x2, x3
    mrs x9, fpsr
    cbnz x9, failed // no quieting or arithmetic flags from any Q transfer

    // Forwarding between Q and scalar instructions must retain the canonical
    // rule: FADD D writes only low64 and clears high64 before the Q store.
    fmov d1, #1.0
    ldr x0, =0x3ff0000000000000 // binary64 1.0
    ldr x9, [x10]
    stp x0, x1, [x10, #320]
    ldr q0, [x10, #320]
    fadd d0, d0, d1
    str q0, [x10, #336]
    ldp x4, x5, [x10, #336]
    ldr x9, =0x4000000000000000 // binary64 2.0
    cmp x4, x9
    b.ne failed
    cbnz x5, failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.balign 16
literal: .quad 0xfff0000000000089, 0x123456789abcdef0
.bss
.balign 4096
buffer: .skip 8192 // both pages of the intentional crossing are backed
