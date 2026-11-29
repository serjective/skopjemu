.equ SYS_write, 1
.equ SYS_getpid, 39
.equ SYS_reboot, 169
.equ STDOUT_FILENO, 1
.equ LINUX_REBOOT_MAGIC1, 0xfee1dead
.equ LINUX_REBOOT_MAGIC2, 672274793
.equ LINUX_REBOOT_CMD_POWER_OFF, 0x4321fedc
.global _start
.section .text
_start:
    mov $SYS_getpid, %eax
    syscall
    cmp $1, %rax
    jne failed
    mov $SYS_write, %eax
    mov $STDOUT_FILENO, %edi
    lea ready(%rip), %rsi
    mov $ready_end-ready, %edx
    syscall
    cmp $ready_end-ready, %rax
    jne failed
    mov $SYS_reboot, %eax
    mov $LINUX_REBOOT_MAGIC1, %edi
    mov $LINUX_REBOOT_MAGIC2, %esi
    mov $LINUX_REBOOT_CMD_POWER_OFF, %edx
    xor %r10d, %r10d
    syscall
failed:
    /* A failed PID/syscall check must never look like successful shutdown. */
    ud2
.section .rodata
ready:
    .ascii "SKOPJEMU_PC_LINUX_PID1_OK\n"
ready_end:
.section .note.GNU-stack,"",@progbits
