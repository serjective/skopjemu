// Numeric GP/FP bridges and fixed-point scaling must share native blocks with
// arithmetic and RAM. Integer register 31 is zero/discard, never SP.
.section .text.start,"ax"
.global _start
_start:
    mov x20, sp
    adrp x10, results
    add x10, x10, :lo12:results
    mov x1, #-3
    mov x2, #3
    mov x11, #1000
    mov x13, #0
    mov x4, #-1 // W results must clear these old upper bits.
loop:
    scvtf d0, x1
    ucvtf s1, w2
    scvtf d2, x1, #1
    ucvtf s3, w2, #1
    fcvtns w4, s3
    fcvtms x5, d2
    fcvtas w6, s3
    fcvtzs x7, d2, #1
    fcvtzu x8, s3, #1
    ucvtf d4, x8
    stp d0, d4, [x10]
    add x13, x13, x4
    subs x11, x11, #1
    b.ne loop
    cmp x13, #2000
    b.ne failed
    cmp x4, #2
    b.ne failed
    cmn x5, #2
    b.ne failed
    cmp x6, #2
    b.ne failed
    cmn x7, #3
    b.ne failed
    cmp x8, #3
    b.ne failed
    ldp x0, x1, [x10]
    ldr x2, =0xc008000000000000 // -3.0
    cmp x0, x2
    b.ne failed
    ldr x2, =0x4008000000000000 // +3.0
    cmp x1, x2
    b.ne failed

    msr fpsr, xzr
    mov x1, #0x8000000000000000 // unsigned 2^63
    ucvtf d0, x1, #64
    fmov x0, d0
    ldr x2, =0x3fe0000000000000 // exactly 0.5
    cmp x0, x2
    b.ne failed
    fcvtzu x2, d0, #64
    cmp x2, x1
    b.ne failed
    mrs x0, fpsr
    cbnz x0, failed

    mov x1, #-1 // UINT64_MAX rounds to 2^64 under nearest-even.
    ucvtf d0, x1
    fmov x0, d0
    ldr x2, =0x43f0000000000000
    cmp x0, x2
    b.ne failed
    fcvtzu x2, d0 // clipping raises IOC, retaining the earlier IXC
    cmp x2, x1
    b.ne failed
    mrs x0, fpsr
    cmp x0, #17 // FPSR.IOC | IXC
    b.ne failed

    msr fpsr, xzr
    fmov d0, #-0.5
    fcvtzu w0, d0 // toward zero is in range: 0 with IXC
    cbnz x0, failed
    mrs x0, fpsr
    cmp x0, #16
    b.ne failed
    fcvtmu w1, d0 // toward -infinity clips to unsigned zero with IOC
    cbnz x1, failed
    mrs x0, fpsr
    cmp x0, #17
    b.ne failed

    msr fpsr, xzr
    scvtf d31, xzr
    fmov x0, d31
    cbnz x0, failed
    ldr x0, =0x7ff8000000000042 // quiet NaN conversion raises IOC even to XZR
    fmov d31, x0
    fcvtzs xzr, d31
    mrs x0, fpsr
    cmp x0, #1
    b.ne failed
    mov x0, sp
    cmp x0, x20
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096
results: .skip 4096 // Whole writable page for native pair stores.
