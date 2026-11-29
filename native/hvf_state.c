#include "hvf_import.h"
#include <string.h>

hv_return_t skopjemu_hvf_get_vector(hv_vcpu_t cpu, uint32_t reg, uint8_t bytes[16]) {
    hv_simd_fp_uchar16_t value;
    const hv_return_t result = hv_vcpu_get_simd_fp_reg(cpu, (hv_simd_fp_reg_t)reg, &value);
    if (result == HV_SUCCESS) memcpy(bytes, &value, sizeof(value));
    return result;
}

hv_return_t skopjemu_hvf_set_vector(hv_vcpu_t cpu, uint32_t reg, const uint8_t bytes[16]) {
    hv_simd_fp_uchar16_t value;
    memcpy(&value, bytes, sizeof(value));
    return hv_vcpu_set_simd_fp_reg(cpu, (hv_simd_fp_reg_t)reg, value);
}
