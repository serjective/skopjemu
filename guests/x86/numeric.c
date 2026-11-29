/* Dyadic inputs keep reductions exact in binary32/64. */
typedef __UINT8_TYPE__ u8;
typedef __UINT32_TYPE__ u32;
typedef __INT32_TYPE__ i32;
typedef __UINT64_TYPE__ u64;
typedef __UINTPTR_TYPE__ word;

#define NOINLINE __attribute__((noinline))
#define ITEMS 128u
#define MATRIX_SIDE 8u
#define ROOT_TERMS 32u /* Perfect squares 1..32 and 33..64; exact sums. */
#define FNV_OFFSET 2166136261u /* FNV-1a 32-bit offset basis and prime. */
#define FNV_PRIME 16777619u

static volatile u32 input_seed = 0x1357u;
/* One extra element permits intentionally unaligned scalar/packed accesses. */
static float left[ITEMS + 1], right[ITEMS + 1], transformed[ITEMS + 1];
static double matrix_left[MATRIX_SIDE * MATRIX_SIDE];
static double matrix_right[MATRIX_SIDE * MATRIX_SIDE];
static double matrix_product[MATRIX_SIDE * MATRIX_SIDE];
static i32 converted[ITEMS];

static NOINLINE void transform(float *restrict output, const float *restrict a,
                               const float *restrict b, word count) {
    for (word index = 0; index < count; ++index) output[index] = 1.5f * a[index] + 0.25f * b[index];
}

static NOINLINE void reduce(const float *a, const float *b, float *sum, float *dot) {
    float total = 0, product = 0;
    for (word index = 0; index < ITEMS; ++index) {
        total += a[index];
        product += a[index] * b[index];
    }
    /* Output pointers avoid x87 floating-return ABI glue in the i686 test. */
    *sum = total;
    *dot = product;
}

static NOINLINE void multiply_matrix(double *restrict output, const double *restrict a,
                                     const double *restrict b) {
    for (word row = 0; row < MATRIX_SIDE; ++row) {
        for (word column = 0; column < MATRIX_SIDE; ++column) {
            double value = 0;
            for (word inner = 0; inner < MATRIX_SIDE; ++inner)
                value += a[row * MATRIX_SIDE + inner] * b[inner * MATRIX_SIDE + column];
            output[row * MATRIX_SIDE + column] = value;
        }
    }
}

static NOINLINE void convert(const float *input, i32 *output) {
    /* All inputs are finite and in range. C truncates toward zero. */
    for (word index = 0; index < ITEMS; ++index) output[index] = (i32)input[index];
}

static NOINLINE void square_roots(float *single, double *wide, u32 count) {
    float single_sum = 0;
    double wide_sum = 0;
    for (u32 index = 1; index <= count; ++index) {
        const float a = (float)index;
        const double b = (double)(index + count);
        single_sum += __builtin_sqrtf(a * a);
        wide_sum += __builtin_sqrt(b * b);
    }
    *single = single_sum;
    *wide = wide_sum;
}

static NOINLINE u32 hash_bytes(const void *data, word count) {
    const u8 *bytes = data;
    u32 value = FNV_OFFSET;
    for (word index = 0; index < count; ++index) value = (value ^ bytes[index]) * FNV_PRIME;
    return value;
}

static u32 float_bits(float value) {
    union { float value; u32 bits; } result = { .value = value };
    return result.bits;
}

static u64 double_bits(double value) {
    union { double value; u64 bits; } result = { .value = value };
    return result.bits;
}

static void output_u32(u32 value) {
    for (u32 byte = 0; byte < 4; ++byte) {
        __asm__ volatile("outb %0, $0xe9" : : "a"((u8)value));
        value >>= 8;
    }
}

void application_main(void) {
    const u32 seed = input_seed;
    /* Odd strides permute power-of-two ranges. Signed offsets give both
     * signs; power-of-two divisors keep every input exactly representable. */
    for (u32 index = 0; index < ITEMS; ++index) {
        left[index + 1] = (float)((i32)((index * 13u + seed) & 255u) - 128) / 8.0f;
        right[index + 1] = (float)((i32)((index * 7u + seed) & 127u) - 64) / 16.0f;
    }
    transform(transformed + 1, left + 1, right + 1, ITEMS);
    float sum, dot;
    reduce(left + 1, right + 1, &sum, &dot);
    convert(transformed + 1, converted);
    for (u32 index = 0; index < MATRIX_SIDE * MATRIX_SIDE; ++index) {
        matrix_left[index] = (double)((i32)((index * 3u + seed) & 31u) - 16) / 4.0;
        matrix_right[index] = (double)((i32)((index * 5u + seed) & 63u) - 32) / 8.0;
    }
    multiply_matrix(matrix_product, matrix_left, matrix_right);
    double matrix_sum = 0;
    for (u32 index = 0; index < MATRIX_SIDE * MATRIX_SIDE; ++index) matrix_sum += matrix_product[index];
    float single_root;
    double wide_root;
    square_roots(&single_root, &wide_root, ROOT_TERMS);
    const u64 matrix_sum_bits = double_bits(matrix_sum), wide_root_bits = double_bits(wide_root);

    output_u32(0x314d554eu); /* Wire marker "NUM1", thirteen little-endian u32 fields. */
    output_u32(sizeof(word) * 8);
    output_u32(hash_bytes(transformed + 1, ITEMS * sizeof(float)));
    output_u32(float_bits(sum));
    output_u32(float_bits(dot));
    output_u32(hash_bytes(matrix_product, sizeof(matrix_product)));
    output_u32((u32)matrix_sum_bits);
    output_u32((u32)(matrix_sum_bits >> 32));
    output_u32(hash_bytes(converted, sizeof(converted)));
    output_u32(float_bits(single_root));
    output_u32((u32)wide_root_bits);
    output_u32((u32)(wide_root_bits >> 32));
    output_u32(!FORCE_SCALAR);
}
