/* No libc or dynamic loader may introduce instructions newer than the PowerPC 750. */
#include <asm/unistd.h>
#include <linux/reboot.h>
#include <linux/utsname.h>

/* Linux PPC32 syscall ABI: r0=number, r3..r8=arguments, r3=result, CR0.SO
 * indicates an errno. Convert that convention to a negative return value.
 */
static long syscall6(unsigned long number, unsigned long a, unsigned long b,
                     unsigned long c, unsigned long d, unsigned long e,
                     unsigned long f)
{
    register unsigned long r0 __asm__("r0") = number;
    register unsigned long r3 __asm__("r3") = a;
    register unsigned long r4 __asm__("r4") = b;
    register unsigned long r5 __asm__("r5") = c;
    register unsigned long r6 __asm__("r6") = d;
    register unsigned long r7 __asm__("r7") = e;
    register unsigned long r8 __asm__("r8") = f;
    __asm__ volatile("sc\n\tbns 1f\n\tneg %0,%0\n1:"
                     : "+r"(r3), "+r"(r0), "+r"(r4), "+r"(r5),
                       "+r"(r6), "+r"(r7), "+r"(r8)
                     : : "r9", "r10", "r11", "r12", "cr0", "ctr", "memory");
    return (long)r3;
}

static void print(const char *text)
{
    unsigned long length = 0;
    while (text[length]) ++length;
    while (length) {
        long count = syscall6(__NR_write, 1, (unsigned long)text, length, 0, 0, 0);
        if (count <= 0) return;
        text += count;
        length -= (unsigned long)count;
    }
}

__attribute__((noreturn)) void _start(void)
{
    struct new_utsname identity;
    long result = syscall6(__NR_uname, (unsigned long)&identity, 0, 0, 0, 0, 0);
    if (result == 0) {
        print("SKOPJEMU_PPC_LINUX_READY ");
        print(identity.release);
        print(" ");
        print(identity.machine);
        print("\n");
    } else {
        print("SKOPJEMU_PPC_LINUX_UNAME_FAILED\n");
    }
    /* PID 1 must not exit. Successful POWER_OFF should stop the PowerMac; if
     * firmware shutdown fails, leave a visible marker and sleep indefinitely.
     */
    syscall6(__NR_sync, 0, 0, 0, 0, 0, 0);
    print("SKOPJEMU_PPC_LINUX_POWEROFF\n");
    syscall6(__NR_reboot, LINUX_REBOOT_MAGIC1, LINUX_REBOOT_MAGIC2,
             LINUX_REBOOT_CMD_POWER_OFF, 0, 0, 0);
    print("SKOPJEMU_PPC_LINUX_POWEROFF_FAILED\n");
    for (;;) syscall6(__NR_pause, 0, 0, 0, 0, 0, 0);
}
