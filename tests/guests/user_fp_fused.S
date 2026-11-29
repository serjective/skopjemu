// All four fused forms share linked blocks with guarded RAM stores. Exact
// cancellation and directed rounding distinguish fused from split arithmetic.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, results
    add x10, x10, :lo12:results
    fmov d1, #1.0
    fmov d2, #2.0
    fmov d3, #3.0
    mov x11, #1000
loop:
    fmadd d4, d1, d2, d3
    fmsub d5, d1, d2, d3
    fnmadd d6, d1, d2, d3
    fnmsub d7, d1, d2, d3
    stp d4, d5, [x10]
    stp d6, d7, [x10, #16]
    subs x11, x11, #1
    b.ne loop
    ldp x0, x1, [x10]
    ldr x2, =0x4014000000000000 // +5
    cmp x0, x2
    b.ne failed
    ldr x2, =0x3ff0000000000000 // +1
    cmp x1, x2
    b.ne failed
    ldp x0, x1, [x10, #16]
    ldr x2, =0xc014000000000000 // -5
    cmp x0, x2
    b.ne failed
    ldr x2, =0xbff0000000000000 // -1
    cmp x1, x2
    b.ne failed

    ldr x0, =0x3ff0000000000001 // 1 + 2^-52
    ldr x1, =0x3feffffffffffffe // 1 - 2^-52
    fmov d1, x0
    fmov d2, x1
    fmov d3, #-1.0
    fmadd d0, d1, d2, d3
    fmov x0, d0
    ldr x1, =0xb970000000000000 // exact -2^-104
    cmp x0, x1
    b.ne failed
    ldr w0, =0x3f800001 // 1 + 2^-23
    ldr w1, =0x3f7ffffe // 1 - 2^-23
    fmov s1, w0
    fmov s2, w1
    fmov s3, #-1.0
    fmadd s0, s1, s2, s3
    fmov x0, d0 // upper S bits must clear
    mov w1, #0xa8800000 // exact -2^-46
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cbnz x0, failed // a separately rounded multiply would incorrectly raise IXC

    mov x0, #(1 << 22) // FPCR.RMode=01, toward +infinity
    msr fpcr, x0
    ldr x0, =0x3ff0000000000001
    fmov d1, x0
    fmov d3, xzr
    fnmadd d0, d1, d1, d3
    fmov x0, d0
    ldr x1, =0xbff0000000000002 // round the negative exact result toward +infinity
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cmp x0, #(1 << 4) // IXC
    b.ne failed

    msr fpcr, xzr
    msr fpsr, xzr
    ldr x0, =0x7ff8000000000042 // quiet addend NaN
    fmov d3, x0
    fnmsub d0, d1, d1, d3
    fmov x0, d0
    ldr x1, =0xfff8000000000042 // negate addend before selecting its payload
    cmp x0, x1
    b.ne failed
    mrs x0, fpsr
    cbnz x0, failed
    ldr x0, =0x7ff0000000000000 // infinity*zero remains observable with a dead result
    fmov d1, x0
    fmov d2, xzr
    fmadd d0, d1, d2, d2
    fmov d0, #1.0
    mrs x0, fpsr
    cmp x0, #1 // IOC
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
