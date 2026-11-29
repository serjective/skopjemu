// Mixed NEON integer/FP, scalar FP, integer branches and Q memory loop.
// Kept deterministic for instruction/block comparison and a separate benchmark.
.equ iterations, 1000
.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    ldr q2, [x10, #16] // 2,3,4,5 as integer lanes.
    eor v3.16b, v3.16b, v3.16b
    ldr q6, [x10, #32] // INT32_MAX in every lane.
    ldr q8, [x10, #48] // Four binary32 ones.
    ldr q9, [x10, #64] // Four binary32 twos.
    fmov d10, xzr
    fmov d11, #1.0
    movz x11, #(iterations & 0xffff)
    movk x11, #(iterations >> 16), lsl #16
    mov x20, x11
loop:
    ldr q1, [x10] // 1,2,3,4; all four lanes survive memory-to-vector bridging.
    add v0.4s, v1.4s, v2.4s
    mla v0.4s, v1.4s, v2.4s // 5,11,19,29; old destination is an input.
    bsl v0.16b, v2.16b, v3.16b // old mask AND V2 -> 0,3,0,5.
    eor v4.16b, v0.16b, v1.16b // 1,1,3,1.
    sqadd v5.4s, v4.4s, v6.4s // All saturate to INT32_MAX, setting QC.
    fadd v7.4s, v8.4s, v9.4s // Exactly 3.0 per lane.
    fadd d10, d10, d11
    stp q0, q7, [x12]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x1, [x12]
    mov x2, #0x300000000
    cmp x0, x2
    b.ne failed
    mov x2, #0x500000000
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #16]
    ldr x2, =0x4040000040400000
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    fmov x0, d5
    fmov x1, v5.d[1]
    ldr x2, =0x7fffffff7fffffff
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    scvtf d12, x20
    fcmp d10, d12
    b.ne failed
    mrs x0, fpsr
    mov x1, #(1 << 27) // FPSR.QC; all FP arithmetic was exact.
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
    .word 1,2,3,4
    .word 2,3,4,5
    .word 0x7fffffff,0x7fffffff,0x7fffffff,0x7fffffff
    .word 0x3f800000,0x3f800000,0x3f800000,0x3f800000
    .word 0x40000000,0x40000000,0x40000000,0x40000000
.bss
.balign 4096
results: .skip 4096 // Whole writable page for guarded Q pairs.
