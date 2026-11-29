typedef __UINT8_TYPE__ u8;
typedef __UINT32_TYPE__ u32;
typedef __INT32_TYPE__ i32;
typedef __UINTPTR_TYPE__ word;

#define NOINLINE __attribute__((noinline))
#define MEMORY_BYTES 1024u
#define SORT_ITEMS 128u
#define STREAM_BYTES 512u
#define FNV_OFFSET 2166136261u /* FNV-1a 32-bit offset basis and prime. */
#define FNV_PRIME 16777619u
#define LCG_MULTIPLIER 1664525u /* Deterministic 32-bit LCG; deliberately not entropy. */
#define LCG_INCREMENT 1013904223u

static volatile u32 input_seed = 0x12345678u; /* Runtime input prevents constant folding. */
static u8 memory_area[MEMORY_BYTES];
static i32 sorted[SORT_ITEMS];
static u8 stream[STREAM_BYTES];
static u8 encoded[2 * STREAM_BYTES]; /* RLE worst case: count/value for every byte. */
static u8 decoded[STREAM_BYTES];

static NOINLINE void copy_bytes(u8 *destination, const u8 *source, word count) {
    for (word index = 0; index < count; ++index) destination[index] = source[index];
}

static NOINLINE void move_bytes(u8 *destination, const u8 *source, word count) {
    /* These pointers always belong to memory_area, so their ordering is defined. */
    if (destination < source) {
        for (word index = 0; index < count; ++index) destination[index] = source[index];
    } else {
        while (count != 0) {
            --count;
            destination[count] = source[count];
        }
    }
}

static NOINLINE void fill_bytes(u8 *destination, u8 value, word count) {
    for (word index = 0; index < count; ++index) destination[index] = value;
}

static NOINLINE u32 hash_bytes(const u8 *bytes, word count) {
    u32 result = FNV_OFFSET;
    for (word index = 0; index < count; ++index) result = (result ^ bytes[index]) * FNV_PRIME;
    return result;
}

static NOINLINE word string_length(const char *text) {
    word result = 0;
    while (text[result] != 0) ++result;
    return result;
}

static NOINLINE void sort_values(i32 *values, i32 first, i32 last) {
    /* Bounded quicksort exercises signed branches, recursion and ABI spills.
     * The middle pivot belongs to the range, so both scans have a sentinel. */
    i32 left = first;
    i32 right = last;
    const i32 pivot = values[first + (last - first) / 2];
    while (left <= right) {
        while (values[left] < pivot) ++left;
        while (values[right] > pivot) --right;
        if (left <= right) {
            const i32 temporary = values[left];
            values[left++] = values[right];
            values[right--] = temporary;
        }
    }
    if (first < right) sort_values(values, first, right);
    if (left < last) sort_values(values, left, last);
}

static NOINLINE u32 lower_bound(const i32 *values, u32 count, i32 key) {
    u32 first = 0;
    while (count != 0) {
        const u32 half = count / 2;
        const u32 middle = first + half;
        if (values[middle] < key) {
            first = middle + 1;
            count -= half + 1;
        } else count = half;
    }
    return first;
}

static NOINLINE word encode_runs(const u8 *source, word count, u8 *destination) {
    word output = 0;
    for (word index = 0; index < count;) {
        const u8 value = source[index];
        word run = 1;
        /* One-byte counts; never read past the final source byte. */
        while (run < 255 && index + run < count && source[index + run] == value) ++run;
        destination[output++] = (u8)run;
        destination[output++] = value;
        index += run;
    }
    return output;
}

static NOINLINE word decode_runs(const u8 *source, word count, u8 *destination) {
    word output = 0;
    for (word index = 0; index < count; index += 2) {
        fill_bytes(destination + output, source[index + 1], source[index]);
        output += source[index];
    }
    return output;
}

static NOINLINE u32 software_popcount(u32 value) {
    u32 count = 0;
    while (value != 0) {
        value &= value - 1;
        ++count;
    }
    return count;
}

static NOINLINE u32 hardware_popcount(u32 value) {
    u32 count;
    __asm__ volatile("popcnt %1, %0" : "=r"(count) : "r"(value) : "cc");
    return count;
}

static NOINLINE u32 popcount_available(void) {
    u32 leaf = 1, subleaf = 0, vendor, features;
    __asm__ volatile("cpuid" : "+a"(leaf), "=b"(vendor), "+c"(subleaf), "=d"(features));
    return (subleaf >> 23) & 1; /* CPUID.1:ECX.POPCNT; never infer from host ISA. */
}

static NOINLINE u32 division_checksum(word seed) {
    word value = seed;
    u32 checksum = FNV_OFFSET;
    for (word index = 1; index <= 97; ++index) {
        /* Unsigned arithmetic wraps at the guest pointer width. A varying
         * nonzero divisor exercises actual DIV, not constant reciprocal code. */
        value = value * (word)LCG_MULTIPLIER + (word)LCG_INCREMENT;
        const word divisor = (value >> (sizeof(word) * 8 - 9)) + index;
        const word quotient = value / divisor;
        const word remainder = value % divisor;
        checksum = (checksum ^ (u32)quotient) * FNV_PRIME;
        checksum = (checksum ^ (u32)remainder) * FNV_PRIME;
        /* Signed division truncates toward zero, including negative dividends. */
        const i32 signed_value = (i32)(value & 0x7fffffu) - 0x400000;
        const i32 signed_divisor = (i32)index;
        checksum = (checksum ^ (u32)(signed_value / signed_divisor)) * FNV_PRIME;
        checksum = (checksum ^ (u32)(signed_value % signed_divisor)) * FNV_PRIME;
    }
    return checksum;
}

static void output_u32(u32 value) {
    for (u32 byte = 0; byte < 4; ++byte) {
        __asm__ volatile("outb %0, $0xe9" : : "a"((u8)value));
        value >>= 8;
    }
}

void application_main(void) {
    const u32 seed = input_seed;
    for (u32 index = 0; index < MEMORY_BYTES; ++index) memory_area[index] = (u8)(index * 37u + seed);
    /* Unaligned nonoverlap, both overlap directions, and zero-length/end
     * pointers. Hash the complete allocation, including untouched canaries. */
    copy_bytes(memory_area + 513, memory_area + 3, 255);
    move_bytes(memory_area + 21, memory_area + 7, 333);
    move_bytes(memory_area + 5, memory_area + 19, 477);
    fill_bytes(memory_area + 777, 0xa5, 91);
    move_bytes(memory_area + MEMORY_BYTES, memory_area, 0);
    const u32 memory_hash = hash_bytes(memory_area, MEMORY_BYTES);
    for (u32 index = 0; index < 127; ++index) memory_area[33 + index] = (u8)('a' + index % 26);
    memory_area[33 + 127] = 0;
    const u32 length = (u32)string_length((const char *)memory_area + 33);

    u32 random = seed;
    for (u32 index = 0; index < SORT_ITEMS; ++index) {
        random = random * LCG_MULTIPLIER + LCG_INCREMENT;
        sorted[index] = (i32)(random >> 16) - 32768;
    }
    sort_values(sorted, 0, SORT_ITEMS - 1);
    const u32 sort_hash = hash_bytes((const u8 *)sorted, sizeof(sorted));
    u32 search_hash = FNV_OFFSET;
    for (i32 key = -33000; key <= 33000; key += 521) {
        search_hash = (search_hash ^ lower_bound(sorted, SORT_ITEMS, key)) * FNV_PRIME;
    }

    for (u32 index = 0; index < STREAM_BYTES; ++index) stream[index] = (u8)(((index / 7) ^ (index / 64)) & 15);
    const word encoded_bytes = encode_runs(stream, STREAM_BYTES, encoded);
    const word decoded_bytes = decode_runs(encoded, encoded_bytes, decoded);
    const u32 use_popcount = popcount_available() && !FORCE_SCALAR;
    u32 (*count_bits)(u32) = use_popcount ? hardware_popcount : software_popcount;
    u32 bit_count = 0;
    for (u32 index = 0; index < SORT_ITEMS; ++index) bit_count += count_bits((u32)sorted[index]);

    output_u32(0x31505041u); /* Wire marker "APP1", then little-endian u32 fields. */
    output_u32(sizeof(word) * 8);
    output_u32(memory_hash);
    output_u32(length);
    output_u32(sort_hash);
    output_u32(search_hash);
    output_u32(division_checksum(seed));
    output_u32((u32)encoded_bytes);
    output_u32(hash_bytes(encoded, encoded_bytes));
    output_u32((u32)decoded_bytes);
    output_u32(hash_bytes(decoded, decoded_bytes));
    output_u32(use_popcount);
    output_u32(bit_count);
}
