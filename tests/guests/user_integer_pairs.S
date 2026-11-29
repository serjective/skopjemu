// Independent assembler expectations for W/X pairs in linked native blocks.
// Distinct elements and nonconsecutive registers expose address/value aliasing.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, buffer
    add x10, x10, :lo12:buffer
    mov x0, #1
    mov x7, #2
    stp x0, x7, [x10]
    mov x11, #1000
loop:
    ldp x0, x7, [x10]
    add x0, x0, #1
    add x7, x7, #2
    stp x0, x7, [x10]
    subs x11, x11, #1
    b.ne loop
    cmp x0, #1001
    b.ne failed
    cmp x7, #2002
    b.ne failed

    // W stores truncate; W loads clear high bits. Sentinel words on each
    // side detect accidentally using the eight-byte host transfer encoding.
    mov x0, #-1
    ldr x7, =0x1234567880000042
    ldr x9, [x10]
    stp x0, x0, [x10, #32]
    stp w7, wzr, [x10, #36] // element-aligned, not pair-aligned
    ldp w0, w7, [x10, #36]
    ldr x9, =0x80000042
    cmp x0, x9
    b.ne failed
    cbnz x7, failed
    ldr w9, [x10, #32]
    cmn w9, #1
    b.ne failed
    ldr w9, [x10, #44]
    cmn w9, #1
    b.ne failed
    ldr x9, [x10]
    stp xzr, x0, [x10, #64]
    ldp x7, xzr, [x10, #64]
    cbnz x7, failed
    ldp xzr, x7, [x10, #64]
    cmp x7, x0
    b.ne failed

    // Without writeback, either destination may overlap Rn. Both elements
    // must use the captured original base, even if the first load replaces it.
    mov x0, #17
    mov x7, #29
    ldr x9, [x10]
    stp x0, x7, [x10, #96]
    add x1, x10, #96
    ldp x1, x7, [x1]
    cmp x1, #17
    b.ne failed
    cmp x7, #29
    b.ne failed
    add x1, x10, #96
    ldp x7, x1, [x1]
    cmp x7, #17
    b.ne failed
    cmp x1, #29
    b.ne failed
    mov x7, #29
    ldr x9, [x10]
    stp w0, w7, [x10, #96]
    add x1, x10, #96
    ldp w1, w7, [x1]
    cmp x1, #17
    b.ne failed
    cmp x7, #29
    b.ne failed
    add x1, x10, #96
    ldp w7, w1, [x1]
    cmp x7, #17
    b.ne failed
    cmp x1, #29
    b.ne failed

    // Negative pre/post displacement and duplicate sources are valid.
    add x1, x10, #160
    ldr x9, [x1]
    stp x0, x0, [x1, #-8]!
    ldp x2, x7, [x1], #16
    cmp x2, x0
    b.ne failed
    cmp x7, x0
    b.ne failed
    add x9, x10, #168
    cmp x1, x9
    b.ne failed
    ldr w9, [x1]
    stp w0, w7, [x1], #-8
    ldp w2, w7, [x1, #8]!
    cmp x2, x0
    b.ne failed
    cmp x7, x0
    b.ne failed
    add x9, x10, #168
    cmp x1, x9
    b.ne failed
    // A store may also use its base as a source when there is no writeback.
    ldr x9, [x1]
    stp x1, x1, [x1]
    ldp x2, x7, [x1]
    cmp x2, x1
    b.ne failed
    cmp x7, x1
    b.ne failed

    sub sp, sp, #32
    ldr x9, [sp]
    stp x0, xzr, [sp, #16]!
    ldp x2, x7, [sp], #-16
    add sp, sp, #32
    cmp x2, x0
    b.ne failed
    cbnz x7, failed

    // Supported cross-page pairs take the full-transfer helper.
    add x1, x10, #4096
    sub x1, x1, #8
    stp x0, x0, [x1]
    ldp x2, x7, [x1]
    cmp x2, x0
    b.ne failed
    cmp x7, x0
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
buffer: .skip 8192 // two guest pages for the intentional crossing
