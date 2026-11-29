.section .text.start,"ax"
.global _start
_start:
 // Exclusives remain outside the software profile. On HVF, X1 is zero and
 // this access faults into the deliberately absent exception vector table.
 ldxr x0, [x1]
