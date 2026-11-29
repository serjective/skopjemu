#include <Hypervisor/Hypervisor.h>
#include <sys/mman.h>
#include <unistd.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
static int check(hv_return_t code, const char *operation) {
    if (code == HV_SUCCESS) return 0;
    fprintf(stderr, "%s failed: 0x%08x\n", operation, (unsigned)code);
    return 1;
}
int main(void) {
    const size_t size = (size_t)getpagesize();
    void *ram = mmap(NULL, size, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANON, -1, 0);
    if (ram == MAP_FAILED) { perror("mmap"); return 1; }
    const uint32_t code[] = {0xd2800862, 0xd2800100, 0xf2b08000, 0xd4000003};
    memcpy(ram, code, sizeof(code));
    int result = 1, created = 0, mapped = 0, cpu_created = 0;
    hv_vcpu_t cpu = 0;
    hv_vcpu_exit_t *exit = NULL;
    if (check(hv_vm_create(NULL), "hv_vm_create")) goto done;
    created = 1;
    if (check(hv_vm_map(ram, 0x40000000, size, HV_MEMORY_READ|HV_MEMORY_WRITE|HV_MEMORY_EXEC), "hv_vm_map")) goto done;
    mapped = 1;
    if (check(hv_vcpu_create(&cpu, &exit, NULL), "hv_vcpu_create")) goto done;
    cpu_created = 1;
    if (check(hv_vcpu_set_reg(cpu, HV_REG_PC, 0x40000000), "set PC") ||
        check(hv_vcpu_set_reg(cpu, HV_REG_CPSR, 0x3c5), "set CPSR") ||
        check(hv_vcpu_set_sys_reg(cpu, HV_SYS_REG_SCTLR_EL1, 0x30d00800), "set SCTLR") ||
        check(hv_vcpu_run(cpu), "hv_vcpu_run")) goto done;
    uint64_t value = 0;
    if (check(hv_vcpu_get_reg(cpu, HV_REG_X2, &value), "get X2")) goto done;
    printf("reason=%u ec=%llu x2=%llu\n", (unsigned)exit->reason,
        (unsigned long long)(exit->exception.syndrome >> 26), (unsigned long long)value);
    result = !(exit->reason == HV_EXIT_REASON_EXCEPTION && (exit->exception.syndrome >> 26) == 0x17 && value == 67);
done:
    if (cpu_created) result |= check(hv_vcpu_destroy(cpu), "hv_vcpu_destroy");
    if (mapped) result |= check(hv_vm_unmap(0x40000000, size), "hv_vm_unmap");
    if (created) result |= check(hv_vm_destroy(), "hv_vm_destroy");
    if (munmap(ram, size)) result = 1;
    return result;
}
