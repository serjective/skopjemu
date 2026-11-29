; AX packs data in AH and the register in AL. DX selects 388h or 38Ah.
%define OPL_PORT 0x388
%define OPL_HIGH 0x38a
fm_write:
    push ax
    push cx
    out dx, al
    mov cx, 6                ; YM3812-compatible address setup delay, status reads.
.address_delay:
    in al, dx
    loop .address_delay
    inc dx
    mov al, ah
    out dx, al
    dec dx
    mov cx, 35               ; Conservative data-write recovery, also valid for YMF262.
.data_delay:
    in al, dx
    loop .data_delay
    pop cx
    pop ax
    ret
fm_setup:
    mov dx, OPL_PORT
    mov ax, 0x6004           ; Mask and clear both timers.
    call fm_write
    mov ax, 0x8004           ; Clear IRQ flags without changing timer controls.
    call fm_write
    in al, dx
    and al, 0xe0
    jnz failure
    mov ax, 0xff02           ; Timer1 preset255 -> one 80-us tick.
    call fm_write
    mov ax, 0x0104
    call fm_write
    mov cx, 65535            ; Bounded detection loop.
.timer:
    in al, dx
    and al, 0xc0
    cmp al, 0xc0
    je .detected
    loop .timer
    jmp failure
.detected:
    mov ax, 0x6004
    call fm_write
    mov ax, 0x8004
    call fm_write
    ; MIDI/FM and master unity; instrument TL keeps the probe quiet.
    mov dx, MIXER_INDEX
    mov al, 0x26
    out dx, al
    inc dx
    mov al, 0xff
    out dx, al
    mov dx, OPL_PORT
    call fm_patch
    call fm_melody
    ret
fm_patch:
    mov ax, 0x2120           ; Modulator: EGT sustain, MULT1.
    call fm_write
    mov ax, 0x2123           ; Carrier: same envelope mode and multiplier.
    call fm_write
    mov ax, 0x2040           ; Modulator TL32 = 24 dB: moderate FM depth.
    call fm_write
    mov ax, 0x1043           ; Carrier TL16 = 12 dB.
    call fm_write
    mov ax, 0xf260           ; Instant attack, slow decay.
    call fm_write
    mov ax, 0xf263
    call fm_write
    mov ax, 0x7480           ; Sustain21 dB, release4.
    call fm_write
    mov ax, 0x7483
    call fm_write
    mov ax, 0x34c0           ; Outputs A/B, feedback2, serial FM.
    call fm_write
    ret
fm_extended:
    mov dx, OPL_HIGH
    mov ax, 0x0105           ; NEW=1, enable high bank and pan gates.
    call fm_write
    call fm_patch
    mov ax, 0x24c0           ; Bank1 right only.
    call fm_write
    mov dx, OPL_PORT
    mov ax, 0x14c0           ; Bank0 left only.
    call fm_write
    mov byte [fm_stereo], 1
    mov word [fm_last], 0xffff
    ret
fm_melody:
    pusha
    mov ax, [irq_count]
    xor dx, dx
    mov cx, 3                ; One note per three DSP buffer interrupts.
    div cx
    cmp ax, [fm_last]
    je .done
    mov [fm_last], ax
    and ax, 7
    shl ax, 1
    mov si, ax
    mov bx, [fm_notes + si]
    mov dx, OPL_PORT
    call fm_note
    cmp byte [fm_stereo], 0
    je .done
    add si, 4                ; Diatonic third, wraps the octave table.
    and si, 15
    mov bx, [fm_notes + si]
    mov dx, OPL_HIGH
    call fm_note
.done:
    popa
    ret
fm_note:
    mov ax, 0x00b0           ; Key off before changing pitch.
    call fm_write
    mov ah, bl
    mov al, 0xa0
    call fm_write
    mov ah, bh
    or ah, 0x30             ; KEYON bit5, BLOCK4 in bits4:2, FNUM[9:8] below.
    mov al, 0xb0
    call fm_write
    ret
fm_stop:
    mov dx, OPL_HIGH
    mov ax, 0x00b0
    call fm_write
    mov dx, OPL_PORT
    call fm_write
    ret
fm_stereo: db 0
fm_last: dw 0xffff
; FNUM values for C4..C5, BLOCK4, 14.31818-MHz master /288.
fm_notes: dw 345, 387, 435, 461, 517, 580, 651, 691
