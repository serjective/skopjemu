.intel_syntax noprefix
.code16
.section .text
.equ debug_port, 0x402
.equ coprocessor_error_ack, 0xf0
.equ slave_vector_base, 0x70
.equ numeric_vector, slave_vector_base+5
.equ stack_top, 0x8000
.equ numeric_control, 0x37b /* FCW: mask everything except zero-divide. */
.global _start
_start:
    cli
    xor ax, ax
    mov ds, ax
    mov ss, ax
    mov sp, stack_top
    /* Firmware owns interrupt routing. Disable the local APIC's hardware
     * enable (IA32_APIC_BASE[11]) so the 8259 INTR reaches the CPU directly. */
    mov ecx, 0x1b
    rdmsr
    and eax, 0xfffff7ff
    wrmsr
    mov word ptr [numeric_vector*4], offset handler
    mov word ptr [numeric_vector*4+2], 0xf000
    mov al, 0x11 /* ICW1: initialize cascaded PICs with ICW4. */
    out 0x20, al
    out 0xa0, al
    mov al, 0x08 /* Master vector base: IBM PC/AT firmware mapping. */
    out 0x21, al
    mov al, slave_vector_base
    out 0xa1, al
    mov al, 4 /* Master ICW3: slave connected to IRQ2. */
    out 0x21, al
    mov al, 2 /* Slave ICW3: cascade identity 2. */
    out 0xa1, al
    mov al, 1 /* ICW4: 8086 mode, explicit EOIs. */
    out 0x21, al
    out 0xa1, al
    mov al, 0xfb /* Only the cascade IRQ2 is unmasked. */
    out 0x21, al
    mov al, 0xdf /* Only slave IRQ5 (system IRQ13) is unmasked. */
    out 0xa1, al
    sti
    mov cx, 2
again:
    fninit
    fldcw word ptr cs:[control]
    fld1
    fldz
    .byte 0xde,0xf9 /* FDIVP ST(1),ST(0): 1/0; unmasked #Z, no pop. */
    fwait
    loop again
    mov dx, debug_port
    mov al, 'P'
    out dx, al
    cli
    hlt
completed:
    jmp completed
.org 0x100
handler:
    push ax
    push dx
    xor al, al
    out coprocessor_error_ack, al
    fwait /* Must retire under IGNNE# even with the pending exception. */
    fnclex
    mov al, 0x20 /* Nonspecific EOI: slave before master. */
    out 0xa0, al
    out 0x20, al
    mov dx, debug_port
    mov al, 'I'
    out dx, al
    pop dx
    pop ax
    iret
.org 0x140
control:
    .word numeric_control
