import struct


def bios_fixture(*, diagnostic_failure=False):
    code = bytearray(b"\xfa\xfc\x31\xc0\x8e\xc0\x8e\xd8")  # CLI; CLD; AX=0; ES=DS=0.

    def dx(port):
        code.extend(b"\xba" + struct.pack("<H", port))  # MOV DX,port.

    def out(port, value):
        dx(port)
        code.extend(bytes((0xB0, value, 0xEE)))  # MOV AL,value; OUT DX,AL.

    def expect(port, value, mask=255):
        dx(port)
        code.extend(bytes((0xEC, 0x24, mask, 0x3C, value, 0x74, 2, 0x0F, 0x0B)))  # IN; AND; CMP; JE over UD2.

    def wait(port, mask, value):
        dx(port)
        code.extend(bytes((0xEC, 0x24, mask, 0x3C, value, 0x75, 0xF9)))  # JNE back seven bytes to IN.

    def dsp(*values):
        for value in values:
            wait(0x22C, 0x80, 0)  # DSP write-buffer ready.
            out(0x22C, value)

    out(0x226, 1)
    out(0x226, 0)
    wait(0x22E, 0x80, 0x80)
    expect(0x22A, 0xAA)
    if diagnostic_failure:
        dsp(0xFF)  # Deliberately unsupported; CLI must report port and value.
    # Detection code probes this DSP port for hardware the card lacks before
    # choosing SB16: Jazz16/ESS clone identification, then Linux's
    # snd_sb_csp_detect. The empty processor socket reads FFh (open bus).
    dsp(0xFB, 0, 0)  # Jazz DMA/IRQ disable probe: consume both bytes, no rerouting.
    dsp(0xFA)  # Jazz16 board revision: one zero byte, then no second reply.
    expect(0x22E, 0x80, 0x80)
    expect(0x22A, 0)
    expect(0x22E, 0, 0x80)
    dsp(0xE7)  # ESS identification: no response from a Creative card.
    expect(0x22E, 0, 0x80)
    dsp(0x05, 0, 0, 0x03)  # CSP codec parameter 00h=00h, then its acknowledgement.
    expect(0x22A, 0xFF)  # Not the parameter: the write was not acknowledged.
    dsp(0x04, 0xFC, 0x0F, 0x83)  # Memory mode, then read register 83h.
    expect(0x22A, 0xFF)
    dsp(0x0E, 0x83, 0x00, 0x0F, 0x83)  # Write its complement and read it back.
    expect(0x22A, 0xFF)  # Unchanged: there is no processor RAM.
    dsp(0x04, 0, 0x08, 0x03)  # Normal mode, then query the chip version.
    expect(0x22A, 0xFF)  # Outside the CSP versions 10h..1Fh.
    expect(0x22E, 0, 0x80)
    dsp(0xE1)
    expect(0x22A, 4)
    expect(0x22A, 5)
    for register, value in ((0x80, 2), (0x81, 0x22)):
        out(0x224, register)
        expect(0x225, value)

    # AdLib timer detection through different aliases of the same address latch.
    out(0x388, 4)
    out(0x389, 0x60)  # Mask/clear both timers.
    out(0x228, 4)
    out(0x221, 0x80)  # Reset flags through the base alias data port.
    expect(0x388, 0, 0xE6)  # Clear flags and OPL3 identification.
    for register, value in ((2, 255), (4, 1)):
        out(0x388, register)
        out(0x389, value)
    wait(0x388, 0xC0, 0xC0)  # 80-us timer1 overflow, with no ISA IRQ.
    for register, value in ((4, 0x60), (4, 0x80), (0x23, 0x21),
                            (0x63, 0xF0), (0x83, 0x0F), (0xA0, 0x44), (0xB0, 0x32)):
        out(0x388, register)
        out(0x389, value)  # 440-Hz carrier while PCM DMA also runs.

    for word in (False, True):
        # 480 independently encoded samples in backed RAM, with an asymmetric
        # word pattern to expose byte/word addressing mistakes in board tests.
        code.extend(b"\xbf\x00\x80\xb8\x80\xff\xb9\xe0\x01\xf3\xab")  # DI=8000h, AX=FF80h, CX=480; REP STOSW.
        base, stride = (0xC0, 2) if word else (0, 1)
        address = 0x4000 if word else 0x8000  # Word DMA address pins omit A0.
        count = 479  # DSP and 8237 counts are transfer units minus one.
        out(0xD6, 0xC0)  # High channel0 cascade for byte DMA.
        out(0xD4, 0)
        out(base + 12 * stride, 0)  # Clear low/high flip-flop.
        out(base + 2 * stride, address & 255)
        out(base + 2 * stride, address >> 8)
        out(base + 3 * stride, count & 255)
        out(base + 3 * stride, count >> 8)
        out(0x8B if word else 0x83, 0)  # DMA page0.
        out(base + 11 * stride, 0x49)  # Single, memory-to-I/O, local channel1.
        out(base + 10 * stride, 1)  # Unmask.
        dsp(0x41, 0xBB, 0x80)  # 48000 Hz, big-endian DSP rate.
        dsp(0xB0 if word else 0xC0, 0x30 if word else 0, count & 255, count >> 8)
        out(0x224, 0x82)  # Mixer interrupt status.
        wait(0x225, 3, 2 if word else 1)
        expect(base + 8 * stride, 2, 2)  # DMA terminal count1 also reached.
        expect(0x22F if word else 0x22E, 0, 0)  # Acknowledge only the correct DSP interrupt.
        expect(0x225, 0, 3)
    dx(0x402)  # Firmware debug console, not serial.
    for byte in b"SB16-DMA8-DMA16-OPL-ok\n":
        code.extend(bytes((0xB0, byte, 0xEE)))
    code.extend(b"\xf4\x0f\x0b")  # HLT; fail if incorrectly resumed without an IRQ handler.
    rom = bytearray(65536)
    rom[:len(code)] = code
    rom[-16:-11] = b"\xea\x00\x00\x00\xf0"  # RESET -> F000:0000.
    return bytes(rom)
