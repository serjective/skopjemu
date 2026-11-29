// Comparisons, flag consumers and integer work must share linked native blocks.
// The later NaN cases also check status effects when NZCV is overwritten.
.section .text.start,"ax"
.global _start
_start:
    fmov d1, #1.0
    fmov d2, #2.0
    fmov s3, #2.0
    fmov s4, #1.0
    mov x11, #1000
    mov x12, #0
loop:
    fcmp d1, d2
    fccmp d2, d1, #0, lt
    fcsel d0, d2, d1, hi
    fcmpe s3, s4
    fccmpe s4, s3, #5, hi
    cset x5, lt
    add x12, x12, x5
    subs x11, x11, #1
    b.ne loop
    cmp x12, #1000
    b.ne failed
    fmov x5, d0
    ldr x6, =0x4000000000000000 // binary64 2.0, selected after greater-than
    cmp x5, x6
    b.ne failed

    mov x9, #((1 << 24) | (1 << 25)) // FPCR.FZ | DN
    msr fpcr, x9
    ldr x9, =((1 << 27) | 2) // FPSR.QC | DZC
    msr fpsr, x9
    ldr x5, =0x7ff0000000000042 // binary64 signaling NaN
    fmov d1, x5
    mov x5, #1 // smallest positive subnormal
    fmov d2, x5
    cmp xzr, xzr // EQ, so NE is false
    fccmpe d1, d2, #10, ne
    mrs x5, nzcv
    mov x6, #(10 << 28) // encoded false-path flags
    cmp x5, x6
    b.ne failed
    mrs x5, fpsr
    cmp x5, x9 // neither IOC nor IDC may be raised
    b.ne failed

    ldr x5, =0x7ff8000000000042 // binary64 quiet NaN
    fmov d1, x5
    fcmp d1, #0.0
    b.vc failed // unordered
    mrs x5, fpsr
    cmp x5, x9 // quiet comparison preserves cumulative status
    b.ne failed
    fcmpe d1, #0.0
    cmp xzr, xzr // dead comparison flags still must not remove IOC
    mrs x5, fpsr
    orr x6, x9, #1 // FPSR.IOC
    cmp x5, x6
    b.ne failed

    mov x5, #0x80000000 // binary32 -0
    fmov s1, w5
    fcmp s1, #0.0
    b.ne failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
