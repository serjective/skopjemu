 .section .text.start,"ax"
 .global _start
_start:
 .inst 0x00000000 // UDF #0: intentionally enter the undefined-instruction vector
