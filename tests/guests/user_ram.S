// Independent scalar RAM fixture for both user comparison modes. Text, writable
// data and stack use distinct permissions; the loop must exercise native hits.
.section .text.start,"ax"
.global _start
_start:
    adrp x10, buffer
    add x10, x10, :lo12:buffer
    mov x11, #1000
loop:
    ldr x0, [x10]
    add x0, x0, #1
    str x0, [x10]
    subs x11, x11, #1
    b.ne loop
    cmp x0, #1000
    b.ne failed

    mov x0, #-1
    str x0, [x10, #16]
    ldrb w1, [x10, #16]
    ldrsb x2, [x10, #16]
    ldrsb w3, [x10, #16]
    ldrh w4, [x10, #16]
    ldrsh x5, [x10, #16]
    ldrsh w6, [x10, #16]
    ldr w7, [x10, #16]
    ldrsw x8, [x10, #16]
    ldr x9, [x10, #16]
    cmp w1, #255
    b.ne failed
    cmn x2, #1
    b.ne failed
    cmn w3, #1
    b.ne failed
    lsr x12, x3, #32 // signed W load must still zero-extend the X register
    cbnz x12, failed
    mov x12, #65535
    cmp x4, x12
    b.ne failed
    cmn x5, #1
    b.ne failed
    cmn w6, #1
    b.ne failed
    lsr x12, x6, #32
    cbnz x12, failed
    cmn w7, #1
    b.ne failed
    lsr x12, x7, #32
    cbnz x12, failed
    cmn x8, #1
    b.ne failed
    cmn x9, #1
    b.ne failed
    strb wzr, [x10, #17] // preserve every byte outside this one-byte store
    ldr x1, [x10, #16]
    ldr x2, =0xffffffffffff00ff
    cmp x1, x2
    b.ne failed
    strh wzr, [x10, #18]
    str wzr, [x10, #20]
    ldr x1, [x10, #16]
    cmp x1, #255
    b.ne failed

    mov x0, #91
    add x1, x10, #32
    str x0, [x1, #8]!
    ldr x2, [x1], #8
    cmp x2, #91
    b.ne failed
    add x3, x10, #48
    cmp x1, x3
    b.ne failed
    mov x3, #8
    str x0, [x10, x3, lsl #3]
    ldr x4, [x10, w3, uxtw #3]
    cmp x4, #91
    b.ne failed
    add x1, x10, #72
    mov w3, #-8
    ldr x5, [x1, w3, sxtw]
    cmp x5, #91
    b.ne failed
    stur x0, [x10, #81] // unaligned Normal user RAM is permitted
    ldur x6, [x10, #81]
    cmp x6, #91
    b.ne failed
    sub sp, sp, #32
    str x0, [sp, #8]
    ldr x1, [sp, #8]
    add sp, sp, #32
    cmp x1, #91
    b.ne failed
    ldr xzr, [x10] // the guarded access must survive dead-value elimination
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.bss
.balign 4096 // one complete writable guest page for native range checks
buffer: .skip 4096
