// Independent scalar square-root/negated-product expectations. The loop must
// retain native links across both numerical operations and guarded pair RAM.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, results
    add x10, x10, :lo12:results
    fmov d1, #4.0
    fmov d3, #3.0
    mov x11, #1000
loop:
    fsqrt d0, d1
    fnmul d2, d0, d3
    stp d0, d2, [x10]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x2, [x10]
    ldr x1, =0x4000000000000000 // +2.0
    cmp x0, x1
    b.ne failed
    ldr x1, =0xc018000000000000 // -6.0
    cmp x2, x1
    b.ne failed

    // FNMUL rounds the positive product before negating it. Under +infinity,
    // (1 + one ulp)^2 rounds to 1 + three ulps, then becomes negative.
    mov x0, #(1 << 22) // FPCR.RMode=01: toward +infinity
    msr fpcr, x0
    ldr x0, =0x3ff0000000000001
    fmov d1, x0
    fnmul d0, d1, d1
    fmov x0, d0
    ldr x1, =0xbff0000000000003
    cmp x0, x1
    b.ne failed
    mov w0, #0x3f800000
    add w0, w0, #1
    fmov s1, w0
    fnmul s0, s1, s1
    fmov x0, d0 // also checks clearing bits [63:32]
    mov w1, #0xbf800000
    add w1, w1, #3
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cmp x0, #(1 << 4) // FPSR.IXC: both products are inexact
    b.ne failed

    // An overwritten square root still raises invalid and restores the
    // cumulative status at the following system-register helper boundary.
    msr fpcr, xzr
    msr fpsr, xzr
    fmov d1, #-1.0
    fsqrt d0, d1
    fmov d1, #4.0
    fsqrt d0, d1
    mrs x0, fpsr
    cmp x0, #1 // FPSR.IOC
    b.ne failed
    fmov x0, d0
    ldr x1, =0x4000000000000000
    cmp x0, x1
    b.ne failed

    // Baseline DN generates the default NaN before FNMUL toggles its sign.
    mov x0, #(1 << 25) // FPCR.DN
    msr fpcr, x0
    fmov s1, wzr
    mov w0, #0x7f800000 // +infinity
    fmov s2, w0
    fnmul s0, s1, s2
    fmov x0, d0
    mov w1, #0xffc00000 // negative default quiet NaN
    cmp x0, x1
    b.ne failed
    msr fpcr, xzr
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096
results: .skip 4096 // wholly backed writable page for native pair transfers
