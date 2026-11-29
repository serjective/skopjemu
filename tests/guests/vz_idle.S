.include "vz_image.inc"
.section .text.start,"ax"
.global _start
_start:
    vz_image_header idle
idle:
    wfi
    b idle
