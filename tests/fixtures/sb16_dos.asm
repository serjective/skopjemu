; HOST_DIAGNOSTICS deliberately issues an unsupported command after success
; so the emulator captures host playback and underrun counters.
bits 16
org 0x100

%define DSP_RESET 0x226
%define DSP_WRITE 0x22c
%define DSP_READ 0x22a
%define DSP_ACK8 0x22e
%define DSP_ACK16 0x22f
%define MIXER_INDEX 0x224
%define MIXER_DATA 0x225
%define DEBUGCON 0x402
%define IRQ_VECTOR 0x0d          ; DOS PIC base8 + IRQ5.
%define BUFFER_UNITS 1024       ; Bytes for DMA1, words for DMA5.
%define RATE 12000              ; Frames per second, including stereo.

start:
    cld
    ; DOS gives a COM program at least one 64-KiB segment. Align scratch to a
    ; physical 4-KiB boundary after this program; 2048 bytes cannot cross the
    ; byte-DMA 64-KiB or word-DMA 128-KiB page boundary.
    mov ax, cs
    add ax, (program_end - $$ + 0x100 + 15) / 16
    add ax, 255
    and ax, 0xff00              ; 256 paragraphs = 4096 bytes.
    mov [buffer_segment], ax
    mov es, ax
    xor di, di
    xor bx, bx
    mov cx, BUFFER_UNITS
.fill8:
    mov al, 96                  ; Unsigned 8-bit center128 +/-32, ~-12 dB.
    cmp bl, 12                  ; 24 samples per period = 500 Hz.
    jb .store8
    mov al, 160
.store8:
    stosb
    inc bl
    cmp bl, 24
    jb .next8
    xor bl, bl
.next8:
    loop .fill8

    mov ax, 0x3500 + IRQ_VECTOR ; DOS get interrupt vector, ES:BX.
    int 0x21
    mov [old_vector], bx
    mov [old_vector + 2], es
    mov dx, handler
    mov ax, 0x2500 + IRQ_VECTOR ; DOS set vector from DS:DX.
    int 0x21
    in al, 0x21
    mov [old_mask], al
    and al, ~(1 << 5)
    out 0x21, al
    sti
    call reset
    mov al, 0xe1
    call dsp
    call read_dsp
    cmp al, 4
    jne failure
    call read_dsp             ; Consume minor version.
    ; Master/voice unity; the fixture itself has low sample amplitude.
    mov dx, MIXER_INDEX
    mov al, 0x22
    out dx, al
    inc dx
    mov al, 0xff
    out dx, al
    dec dx
    mov al, 4
    out dx, al
    inc dx
    mov al, 0xff
    out dx, al

%ifdef OPL_MUSIC
    call fm_setup
%endif
    ; Channel4 cascade, channel1 single auto-init memory-to-I/O.
    mov dx, 0xd6
    mov al, 0xc0
    out dx, al
    mov dx, 0xd4
    xor al, al
    out dx, al
    mov al, 5                 ; Mask channel1 before programming.
    out 0x0a, al
    xor al, al
    out 0x0c, al              ; Clear shared address/count byte pointer.
    mov ax, [buffer_segment]
    shl ax, 4                 ; Byte address low16.
    out 2, al
    mov al, ah
    out 2, al
    mov ax, BUFFER_UNITS - 1
    out 3, al
    mov al, ah
    out 3, al
    mov ax, [buffer_segment]
    shr ax, 12                ; Physical page[23:16].
    out 0x83, al
    mov al, 0x59              ; Single auto-init, memory-to-I/O, channel1.
    out 0x0b, al
    mov al, 1
    out 0x0a, al
    call rate
    mov al, 0xc6              ; 8-bit auto-init with FIFO.
    call dsp
    xor al, al                ; Mono unsigned PCM.
    call dsp
    call length
    mov bx, 12                ; 12 * 1024 / 12000 = 1.024 seconds.
    call wait_irqs
    call reset
    mov al, 5
    out 0x0a, al

    ; Reuse the same backed buffer for signed 16-bit stereo. Alternate signs
    ; between L/R; each channel repeats a 24-frame waveform at 500 Hz.
    mov ax, [buffer_segment]
    mov es, ax
    xor di, di
    xor bx, bx
    mov cx, BUFFER_UNITS / 2
.fill16:
    mov ax, -8192             ; ~-12 dB signed amplitude.
    cmp bl, 12
    jb .store16
    neg ax
.store16:
    stosw                     ; Left channel.
    neg ax
    stosw                     ; Right channel, opposite polarity.
    inc bl
    cmp bl, 24
    jb .next16
    xor bl, bl
.next16:
    loop .fill16
%ifdef OPL_MUSIC
    call fm_extended
%endif
    mov byte [word_mode], 1
    mov word [irq_count], 0
    mov dx, 0xd4
    mov al, 5
    out dx, al                ; Mask system channel5 (local channel1).
    mov dx, 0xd8
    xor al, al
    out dx, al
    mov ax, [buffer_segment]
    shl ax, 3                 ; Word address[15:0] = physical address >>1.
    mov dx, 0xc4
    out dx, al
    mov al, ah
    out dx, al
    mov ax, BUFFER_UNITS - 1
    mov dx, 0xc6
    out dx, al
    mov al, ah
    out dx, al
    mov ax, [buffer_segment]
    shr ax, 12
    out 0x8b, al
    mov dx, 0xd6
    mov al, 0x59
    out dx, al
    mov dx, 0xd4
    mov al, 1
    out dx, al
    call rate
    mov al, 0xb6              ; 16-bit auto-init with FIFO.
    call dsp
    mov al, 0x30              ; Stereo signed.
    call dsp
    call length
    mov bx, 24                ; 24 * 512 stereo frames / 12000 = 1.024 s.
    call wait_irqs
    ; Keep the stream alive for host queue startup/drain; silence would also
    ; work. DOS's timer continues during these 18 BIOS ticks (~one second).
    mov ah, 0
    int 0x1a
    mov bx, dx
.drain:
    mov ah, 0
    int 0x1a
    sub dx, bx
    cmp dx, 18
    jb .drain
    mov si, success
    call message
%ifdef HOST_DIAGNOSTICS
    mov al, 0xff              ; Deliberate unsupported command: capture audio status.
    call dsp
%endif
    jmp cleanup

failure:
    mov si, failed
    call message
    mov byte [exit_status], 1
cleanup:
%ifdef OPL_MUSIC
    call fm_stop
%endif
    ; Stop even a failed probe without waiting for another DSP response, then
    ; restore ownership before DOS can free this handler's memory.
    cli
    mov dx, DSP_RESET
    mov al, 1
    out dx, al
    mov al, 5
    out 0x0a, al              ; Mask byte channel1.
    mov dx, 0xd4
    out dx, al                ; Mask word channel5.
    mov al, [old_mask]
    out 0x21, al
    lds dx, [old_vector]
    mov ax, 0x2500 + IRQ_VECTOR
    int 0x21
    sti
    mov ah, 0x4c
    mov al, [cs:exit_status]
    int 0x21

wait_irqs:
    ; Bound by BIOS timer: a broken IRQ route fails instead of hanging DOS.
    push bx
    mov ah, 0
    int 0x1a
    mov bp, dx
    pop bx
.wait:
%ifdef OPL_MUSIC
    call fm_melody
%endif
    cmp [irq_count], bx
    jae .done
    mov ah, 0
    int 0x1a
    sub dx, bp
    cmp dx, 91                ; Five seconds at 18.2 Hz.
    ja failure
    jmp .wait
.done:
    ret
handler:
    push ax
    push dx
    inc word [cs:irq_count]
    mov dx, DSP_ACK8
    cmp byte [cs:word_mode], 0
    je .ack
    inc dx
.ack:
    in al, dx
    mov al, 0x20              ; Non-specific PIC EOI after DSP acknowledgement.
    out 0x20, al
    pop dx
    pop ax
    iret
reset:
    mov dx, DSP_RESET
    mov al, 1
    out dx, al
    ; I/O delay: repeated status reads exceed the documented 3 us pulse.
    mov cx, 32
.delay:
    in al, dx
    loop .delay
    xor al, al
    out dx, al
    call read_dsp
    cmp al, 0xaa
    jne failure
    ret
read_dsp:
    mov dx, DSP_ACK8
.wait:
    in al, dx
    test al, 0x80
    jz .wait
    mov dx, DSP_READ
    in al, dx
    ret
dsp:
    push ax
    mov dx, DSP_WRITE
.wait:
    in al, dx
    test al, 0x80
    jnz .wait
    pop ax
    out dx, al
    ret
rate:
    mov al, 0x41
    call dsp
    mov al, RATE >> 8
    call dsp
    mov al, RATE & 255
    call dsp
    ret
length:
    mov al, (BUFFER_UNITS - 1) & 255
    call dsp
    mov al, (BUFFER_UNITS - 1) >> 8
    call dsp
    ret
message:
    lodsb
    test al, al
    jz .done
    mov dx, DEBUGCON
    out dx, al
    jmp message
.done:
    ret
old_vector: dd 0
old_mask: db 0
word_mode: db 0
exit_status: db 0
irq_count: dw 0
buffer_segment: dw 0
%ifdef OPL_MUSIC
success: db 'DOS-SB16-PCM-OPL2-OPL3-ok', 13, 10, 0
%else
success: db 'DOS-SB16-8bit-16bit-IRQ5-ok', 13, 10, 0
%endif
failed: db 'DOS-SB16-failed', 13, 10, 0
%ifdef OPL_MUSIC
%include "tests/fixtures/opl_music.inc"
%endif
program_end:
