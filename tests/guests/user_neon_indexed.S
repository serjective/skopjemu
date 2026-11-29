.equ iterations, 1000
.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    mov x0, #(1 << 27) // FPSR.QC must survive all numerical operations.
    msr fpsr, x0
    ldr x11, =iterations
loop:
    ldp q1, q2, [x10]
    ldp q3, q4, [x10, #32]
    ldr q31, [x10, #64] // Coefficients 1,2,3,4, including upper-half lanes.
    fmul v0.4s, v1.4s, v31.s[0]
    fmla v0.4s, v2.4s, v31.s[1]
    fmla v0.4s, v3.4s, v31.s[2]
    fmla v0.4s, v4.4s, v31.s[3] // Column dot products: 90,100,110,120.
    fmls v0.4s, v4.4s, v31.s[3]
    fmla v0.4s, v4.4s, v31.s[3] // Undo and redo the fourth term exactly.
    fmulx v6.4s, v0.4s, v31.s[0]
    fmul s7, s0, v31.s[1] // 180.
    fmla s7, s0, v31.s[0] // 270.
    fmls s7, s0, v31.s[0] // 180.
    fmulx s8, s7, v31.s[1] // 360, with unused lanes clear.
    stp q0, q6, [x12]
    str q8, [x12, #32]
    subs x11, x11, #1
    b.ne loop
    ldr x2, =0x42c8000042b40000 // Binary32 100 and 90.
    ldr x3, =0x42f0000042dc0000 // Binary32 120 and 110.
    ldp x0, x1, [x12]
    cmp x0, x2
    b.ne failed
    cmp x1, x3
    b.ne failed
    ldp x0, x1, [x12, #16]
    cmp x0, x2
    b.ne failed
    cmp x1, x3
    b.ne failed
    ldp x0, x1, [x12, #32]
    mov x2, #0x43b40000 // Scalar binary32 360; the other 96 result bits clear.
    cmp x0, x2
    b.ne failed
    cbnz x1, failed
    mrs x0, fpsr
    mov x1, #(1 << 27)
    cmp x0, x1
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.section .rodata
.balign 16
inputs:
    .word 0x3f800000,0x40000000,0x40400000,0x40800000 // 1,2,3,4.
    .word 0x40a00000,0x40c00000,0x40e00000,0x41000000 // 5,6,7,8.
    .word 0x41100000,0x41200000,0x41300000,0x41400000 // 9,10,11,12.
    .word 0x41500000,0x41600000,0x41700000,0x41800000 // 13,14,15,16.
    .word 0x3f800000,0x40000000,0x40400000,0x40800000 // Coefficients.
.bss
.balign 4096
results: .skip 4096 // Writable page for guarded Q transfers.
