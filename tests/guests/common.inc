// Independent bare-metal fixture definitions. PL011 is at physical 0x09000000;
// UARTCR(+0x30)=UARTEN[0]|TXE[8]|RXE[9]. DR(+0) transmits its low byte.
// PSCI SYSTEM_OFF is SMC32 function 0x84000008 in W0; SMC #0 is the conduit.
 .macro uart_init
 mov x10, #0x09000000
 mov w0, #0x301
 str w0, [x10, #0x30]
 .endm
 .macro off
 mov w0, #8
 movk w0, #0x8400, lsl #16
 smc #0
 b .
 .endm
 .macro emit byte
 mov w0, #\byte
 strb w0, [x10]
 .endm
