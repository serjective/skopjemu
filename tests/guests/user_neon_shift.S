// Same-width NEON scaling and bit insertion with signed low-byte shift counts.
.equ iterations, 1000
.equ result_bytes, 80 // Five full vector results.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, inputs
    add x10, x10, :lo12:inputs
    adrp x12, results
    add x12, x12, :lo12:results
    msr fpsr, xzr
    mov x0, #(15 << 22) // FPCR RMode/FZ/DN do not affect integer shifts.
    msr fpcr, x0
    ldr x11, =iterations
loop:
    ldp q1, q2, [x10]
    sshl v3.8h, v1.8h, v2.8h
    sqrshl v4.8h, v1.8h, v2.8h
    srshr v5.8h, v1.8h, #1
    sqshlu v6.8h, v1.8h, #1
    mov v7.16b, v1.16b
    sri v7.8h, v5.8h, #4
    sli v7.8h, v6.8h, #3
    ursra v7.8h, v4.8h, #16 // Full-width rounded right shift contributes a carry bit.
    stp q3, q4, [x12]
    stp q5, q6, [x12, #32]
    str q7, [x12, #64]
    subs x11, x11, #1
    b.ne loop
    adrp x13, expected
    add x13, x13, :lo12:expected
    mov x14, #result_bytes
check:
    ldrb w0, [x12], #1
    ldrb w1, [x13], #1
    cmp w0, w1
    b.ne failed
    subs x14, x14, #1
    b.ne check
    mrs x0, fpsr
    mov x1, #(1 << 27) // Only saturation QC is raised, never numeric FP exceptions.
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
    // Halfword signed extrema/rounding ties, then deliberately poisoned count upper bytes.
    .hword 0x8000,0x8001,0xfffd,0xffff,0x0,0x1,0x3fff,0x7fff
    .hword 0x80ff,0x7f01,0xf0,0xff10,0x807f,0x7f80,0x8002,0x7ffe
expected:
    // Independent integer-model results: SSHL, SQRSHL, SRSHR, SQSHLU, then SRI/SLI/URSRA.
    .hword 0xc000,0x2,0xffff,0x0,0x0,0x0,0xfffc,0x1fff
    .hword 0xc000,0x8000,0x0,0x8000,0x0,0x0,0x7fff,0x2000
    .hword 0xc000,0xc001,0xffff,0x0,0x0,0x1,0x2000,0x4000
    .hword 0x0,0x0,0x0,0x0,0x0,0x2,0x7ffe,0xfffe
    .hword 0x1,0x1,0x7,0x1,0x0,0x10,0xfff0,0xfff0
.bss
.balign 4096
results: .skip 4096 // Writable page for guarded Q transfers.
