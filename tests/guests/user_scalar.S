.section .text.start,"ax"
.global _start
_start:
    adrp x10, counter
    add x10, x10, :lo12:counter
    mov x11, #1000
    fmov d0, #1.0
    fmov d1, #1.0
loop:
    ldr x4, [x10]
    fadd d0, d0, d1
    fmul d2, d0, d1
    fsub d3, d2, d1
    add x4, x4, #1
    str x4, [x10]
    subs x11, x11, #1
    b.ne loop
    cmp x4, #1000
    b.ne failed
    fcvtzu x0, d0
    cmp x0, #1001
    b.ne failed
    fcvtzu x0, d2
    cmp x0, #1001
    b.ne failed
    fcvtzu x0, d3
    cmp x0, #1000
    b.ne failed

    fmov s1, #2.0
    fmov s2, #4.0
    fadd s0, s1, s2
    fmul s0, s0, s1
    fdiv s0, s0, s2
    fsub s0, s0, s1
    fmax s3, s0, s2
    fmin s4, s0, s2
    fmaxnm s5, s0, s2
    fminnm s6, s0, s2
    // Inspect the whole low 64 bits: each S result must zero bits [63:32].
    fmov x0, d0
    mov x1, #0x3f800000 // IEEE binary32 1.0
    cmp x0, x1
    b.ne failed
    fmov x0, d4
    cmp x0, x1
    b.ne failed
    fmov x0, d6
    cmp x0, x1
    b.ne failed
    mov x1, #0x40800000 // IEEE binary32 4.0
    fmov x0, d3
    cmp x0, x1
    b.ne failed
    fmov x0, d5
    cmp x0, x1
    b.ne failed

    fmov d8, #1.0
    fmov d9, xzr
    msr fpsr, xzr
    fdiv d10, d8, d9 // dead +infinity result must still set FPSR.DZC[1]
    fadd d10, d8, d8
    mrs x0, fpsr
    cmp x0, #2
    b.ne failed
    // Change FPCR.RMode[23:22] between native chains. 1 + half an S ulp
    // rounds upward to the next representable S, rather than nearest-even.
    mov x0, #0x3f800000
    fmov s0, w0
    mov x0, #0x33800000
    fmov s1, w0
    mov x0, #(1 << 22)
    msr fpcr, x0
    fadd s0, s0, s1
    msr fpcr, xzr
    fmov w0, s0
    mov x1, #0x3f800000
    add x1, x1, #1
    cmp x0, x1
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096 // complete writable page for the native RAM window
counter: .skip 4096
