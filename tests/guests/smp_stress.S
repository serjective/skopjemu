.equ CPU_COUNT, 4 // every configured CPU stays active across lifecycle operations
.equ MEMORY_TEST, 1 // cached Normal RAM, exclusive accesses and broadcast TLBI
.equ LIFECYCLE_TEST, 1 // unbounded rounds, stopped by the session acceptance driver
.include "smp_rendezvous.inc"
