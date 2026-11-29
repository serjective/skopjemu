.equ iterations, 1000
.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    ldr x6, =0xfedcba9880008001 // Lane copies use the low halfword, never its upper bits.
    ldr x0, =0x0800009f // FPSR.QC, IDC and all five cumulative arithmetic flags.
    msr fpsr, x0
    mov x0, #(15 << 22) // All RMode/FZ/DN control bits; routing ignores them.
    msr fpcr, x0
    ldr x11, =iterations
loop:
    ldp q0, q1, [x10] // Byte sequences 0..15 and 16..31.
    zip1 v2.16b, v0.16b, v1.16b
    zip2 v3.16b, v0.16b, v1.16b
    uzp1 v4.16b, v2.16b, v3.16b // Recover 0..15.
    uzp2 v5.16b, v2.16b, v3.16b // Recover 16..31.
    trn1 v6.4s, v4.4s, v5.4s
    trn2 v7.4s, v4.4s, v5.4s
    ext v8.16b, v6.16b, v7.16b, #12 // Bytes 24..27,4..7,20..23,12..15.
    dup v9.4s, v8.s[3]
    ins v9.b[15], v8.b[0]
    dup v10.8h, w6
    ins v9.h[0], w6
    umov w7, v9.s[3]
    smov x8, v10.h[7]
    add v11.8h, v10.8h, v10.8h // 0x8001+0x8001 wraps to 2 without setting QC.
    stp q9, q10, [x12]
    str q11, [x12, #32]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x1, [x12]
    ldr x2, =0x0f0e0d0c0f0e8001
    cmp x0, x2
    b.ne failed
    ldr x2, =0x180e0d0c0f0e0d0c
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #16]
    ldr x2, =0x8001800180018001
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x12, #32]
    ldr x2, =0x0002000200020002
    cmp x0, x2
    b.ne failed
    cmp x1, x2
    b.ne failed
    ldr x2, =0x180e0d0c // UMOV W zeroes the high 32 bits of X7.
    cmp x7, x2
    b.ne failed
    ldr x2, =0xffffffffffff8001 // SMOV X sign-extends the selected halfword.
    cmp x8, x2
    b.ne failed
    mrs x0, fpsr
    ldr x1, =0x0800009f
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
    .byte 0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
    .byte 16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
.bss
.balign 4096
results: .skip 4096 // Writable page for guarded Q transfers.
