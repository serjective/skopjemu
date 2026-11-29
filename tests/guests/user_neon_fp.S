.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    ldp q1, q2, [x10] // Four ones and four twos.
    ldp q0, q11, [x10, #32] // Accumulator fours, negative twos for absolute comparisons.
    ldr q10, [x10, #64] // Positive infinities.
    eor v9.16b, v9.16b, v9.16b
    mov x0, #(1 << 27) // Seed FPSR.QC; numerical instructions must retain it.
    msr fpsr, x0
    mov x11, #1000
loop:
    fmla v0.4s, v1.4s, v2.4s
    fmls v0.4s, v1.4s, v2.4s // Restore four exactly each iteration.
    fabd v3.4s, v0.4s, v2.4s // Two.
    fcmeq v4.4s, v3.4s, v2.4s
    fcmgt v5.4s, v0.4s, v3.4s
    facge v6.4s, v11.4s, v2.4s
    fcmge v12.4s, v0.4s, v3.4s
    facgt v13.4s, v11.4s, v1.4s
    frecps v7.4s, v9.4s, v10.4s // 0*infinity special case -> 2, no IOC.
    frsqrts v8.4s, v9.4s, v10.4s // Special case -> 1.5, no IOC.
    stp q0, q3, [x12]
    stp q7, q8, [x12, #32]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x1, [x12]
    ldr x2, =0x4080000040800000 // Two binary32 fours per qword.
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #16]
    ldr x2, =0x4000000040000000 // Two binary32 twos per qword.
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #32]
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #48]
    ldr x2, =0x3fc000003fc00000 // Two binary32 values of 1.5 per qword.
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    // Every true lane mask is all ones; integer NZCV is independent.
    fmov x0, d4
    fmov x1, v4.d[1]
    cmn x0, #1
    b.ne failed
    cmn x1, #1
    b.ne failed
    fmov x0, d5
    fmov x1, v5.d[1]
    cmn x0, #1
    b.ne failed
    cmn x1, #1
    b.ne failed
    fmov x0, d6
    fmov x1, v6.d[1]
    cmn x0, #1
    b.ne failed
    cmn x1, #1
    b.ne failed
    fmov x0, d12
    fmov x1, v12.d[1]
    cmn x0, #1
    b.ne failed
    cmn x1, #1
    b.ne failed
    fmov x0, d13
    fmov x1, v13.d[1]
    cmn x0, #1
    b.ne failed
    cmn x1, #1
    b.ne failed
    mrs x0, fpsr
    mov x1, #(1 << 27)
    cmp x0, x1
    b.ne failed

    // (1+2^-23)*(1-2^-23)-1 is exactly -2^-46; separate operations lose it.
    ldr x0, =0xbf800000bf800000
    fmov d0, x0
    ldr x0, =0x3f8000013f800001
    fmov d1, x0
    ldr x0, =0x3f7ffffe3f7ffffe
    fmov d2, x0
    fmla v0.2s, v1.2s, v2.2s
    fmov x0, d0
    ldr x2, =0xa8800000a8800000
    cmp x0, x2
    b.ne failed
    fmov x0, v0.d[1]
    cbnz x0, failed
    mrs x0, fpsr
    cmp x0, x1
    b.ne failed

    ldr x0, =0x7fc000427fc00042 // Quiet NaNs: only ordered comparisons set IOC.
    fmov d1, x0
    fcmeq v0.2s, v1.2s, v2.2s
    mrs x0, fpsr
    cmp x0, x1
    b.ne failed
    fcmgt v0.2s, v1.2s, v2.2s
    mrs x0, fpsr
    add x1, x1, #1 // Seeded QC | IOC.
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
    .word 0x3f800000,0x3f800000,0x3f800000,0x3f800000 // Ones.
    .word 0x40000000,0x40000000,0x40000000,0x40000000 // Twos.
    .word 0x40800000,0x40800000,0x40800000,0x40800000 // Fours.
    .word 0xc0000000,0xc0000000,0xc0000000,0xc0000000 // Negative twos.
    .word 0x7f800000,0x7f800000,0x7f800000,0x7f800000 // Infinities.
.bss
.balign 4096
results: .skip 4096 // Whole writable page for guarded Q pairs.
