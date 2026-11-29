// Freestanding test ABI v1. X8 selects exit=0, write=1, checkpoint=2.
.section .text.start,"ax"
.global _start
_start:
    mov x3, #67
    mov x4, #9
    mul x5, x3, x4
    sub x5, x5, #603
    cbnz x5, failed
    adrp x0, message
    add x0, x0, :lo12:message
    mov x1, #8 // byte count of "Skopje!\n"
    mov x8, #1
    svc #0
    mov x0, #67 // checkpoint tag, preserved by the service
    mov x8, #2
    svc #0
    cmp x0, #67
    b.ne failed
    mov x0, #0
    mov x8, #0
    svc #0
failed:
    mov x0, #1
    mov x8, #0
    svc #0
.section .rodata,"a"
message: .ascii "Skopje!\n"
