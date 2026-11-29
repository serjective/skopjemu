#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ELF_HEADER_BYTES = 64
PROGRAM_HEADER_BYTES = 56
CODE_FILE_OFFSET = 4096
# ESR_EL1.EC[31:26] identifies an instruction abort from a lower exception level.
INSTRUCTION_ABORT_FROM_EL0 = 0x20
# ESR_EL1.ISS.IFSC[5:0]; the user test environment reports level-3 faults.
INSTRUCTION_FAULT_STATUS_MASK = 0x3f
LEVEL3_PERMISSION_FAULT = 0x0f
LEVEL3_TRANSLATION_FAULT = 0x07


def image(words, *, address=0, flags=5, memory_bytes=None):
    """One PT_LOAD, p_vaddr deliberately distinct from ignored p_paddr."""
    code = struct.pack('<' + 'I' * len(words), *words)
    header = bytearray(CODE_FILE_OFFSET)
    header[:16] = b'\x7fELF\x02\x01\x01' + bytes(9)  # ELF64 little endian
    struct.pack_into('<HHIQQQIHHHHHH', header, 16, 2, 183, 1, address, ELF_HEADER_BYTES, 0, 0,
                     ELF_HEADER_BYTES, PROGRAM_HEADER_BYTES, 1, 0, 0, 0)
    struct.pack_into('<IIQQQQQQ', header, ELF_HEADER_BYTES, 1, flags, CODE_FILE_OFFSET, address,
                     0xdead0000, len(code), memory_bytes or len(code), 4096)
    return header + code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    with tempfile.TemporaryDirectory(prefix='skopjemu-user-') as temporary:
        directory = Path(temporary)

        def run(data=None, *, fixture=None, options=(), expected=0, status='exit'):
            path = directory / 'fixture.elf'
            if fixture:
                path = fixture
            else:
                path.write_bytes(data)
            previous = None
            for comparison in ('--compare', '--compare-blocks'):
                result = subprocess.run([binary, '--image', str(path), comparison, '--jit-fallback', 'error',
                                         '--jit-stats', *options], input=b'', capture_output=True, timeout=15)
                assert result.returncode == expected, (comparison, result.returncode, result.stdout, result.stderr)
                report = json.loads(result.stderr)
                assert report['status'] == status and report['fallback'] == 0, report
                observable = (result.stdout, *(report[key] for key in
                    ('status', 'exit_status', 'pc', 'syndrome', 'address', 'attempts')))
                assert previous is None or previous == observable, (previous, observable)
                previous = observable
            return result, report

        result, report = run(fixture=ROOT / 'build/guests/user.elf')
        assert result.stdout == b'Skopje!\n' and report['compiled'] > 0 and report['helpers'] > 0
        assert report['blocks'] > 0
        _, report = run(fixture=ROOT / 'build/guests/user_ram.elf')
        assert report['native_memory'] > 1000 and report['linked_blocks'] > 0, report
        assert 0 < report['memory_exits'] < 100, report
        _, report = run(fixture=ROOT / 'build/guests/user_scalar.elf')
        assert report['block_float'] > 2000 and report['native_memory'] > 1000, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_numerical.elf')
        assert report['block_float'] > 1900 and report['native_memory'] > 1900, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_bits.elf')
        assert report['compiled'] > 13000 and report['helpers'] < 100, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_compare.elf')
        assert report['block_float'] > 3500 and report['linked_blocks'] > 0, report
        assert report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_fused.elf')
        assert report['block_float'] > 3800 and report['native_memory'] > 3800, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_round.elf')
        assert report['block_float'] > 6000 and report['native_memory'] > 1800, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_integer.elf')
        assert report['block_float'] > 8500 and report['native_memory'] > 1800, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_precision.elf')
        assert report['block_float'] > 5500 and report['native_memory'] > 1800, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon.elf')
        assert report['block_vector'] > 5500 and report['block_float'] > 900, report
        assert report['native_memory'] > 5500 and report['linked_blocks'] > 0, report
        assert report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon_fp.elf')
        assert report['block_vector'] > 9000 and report['native_memory'] > 7000, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon_indexed.elf')
        assert report['block_vector'] > 9000 and report['native_memory'] > 13000, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon_route.elf')
        assert report['block_vector'] > 11000 and report['native_memory'] > 8500, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon_table.elf')
        # block_vector counts emitted table slices; a four-register lookup has four.
        assert report['block_vector'] > 16000 and report['native_memory'] > 16000, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_neon_shift.elf')
        assert report['block_vector'] > 7000 and report['native_memory'] > 13000, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_scalar_memory.elf')
        assert report['native_memory'] > 1000 and report['block_float'] > 900, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_fp_pairs.elf')
        assert report['native_memory'] > 3000 and report['block_float'] > 1800, report
        assert report['linked_blocks'] > 0 and report['fp_exits'] == 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_integer_pairs.elf')
        assert report['native_memory'] > 3000 and report['linked_blocks'] > 0, report
        _, report = run(fixture=ROOT / 'build/guests/user_q_memory.elf')
        assert report['native_memory'] > 11000 and report['linked_blocks'] > 0, report
        assert report['fp_exits'] == 0, report
        # MOV X0,#0; MOV X8,#0; SVC #0. Address zero is a valid entry point.
        exit_words = [0xd2800000, 0xd2800008, 0xd4000001]
        _, report = run(image(exit_words))
        assert report['pc'] == 8 and report['attempts'] == 3, report
        # Split the first instruction across two adjacent PT_LOAD ranges in
        # one host page. Each byte must have execute permission independently.
        split = image(exit_words)
        struct.pack_into('<H', split, 56, 2)  # e_phnum: two program headers
        struct.pack_into('<IIQQQQQQ', split, ELF_HEADER_BYTES, 1, 5, CODE_FILE_OFFSET,
                         0, 0, 1, 1, 1)  # one RX byte, byte-aligned segment
        second_header = ELF_HEADER_BYTES + PROGRAM_HEADER_BYTES
        remaining_code_bytes = len(exit_words) * 4 - 1  # A64 words are four bytes
        struct.pack_into('<IIQQQQQQ', split, second_header, 1, 5, CODE_FILE_OFFSET + 1,
                         1, 1, remaining_code_bytes, remaining_code_bytes, 1)
        run(split)
        nonexecutable = bytearray(split)
        struct.pack_into('<I', nonexecutable, second_header + 4, 4)  # PF_R only
        _, report = run(nonexecutable, expected=1, status='trap')
        assert report['pc'] == 0 and report['syndrome'] >> 26 == INSTRUCTION_ABORT_FROM_EL0
        assert report['syndrome'] & INSTRUCTION_FAULT_STATUS_MASK == LEVEL3_PERMISSION_FAULT
        gap = bytearray(split)
        struct.pack_into('<Q', gap, second_header + 16, 2)  # p_vaddr leaves byte 1 unmapped
        _, report = run(gap, expected=1, status='trap')
        assert report['pc'] == 0 and report['syndrome'] >> 26 == INSTRUCTION_ABORT_FROM_EL0
        assert report['syndrome'] & INSTRUCTION_FAULT_STATUS_MASK == LEVEL3_TRANSLATION_FAULT
        # B . consumes the exact requested attempt budget in both engines.
        _, report = run(image([0x14000000]), options=('--max-instructions', '31'), expected=124, status='limit')
        assert report['attempts'] == 31 and report['pc'] == 0
        assert report['linked_blocks'] > 0 and report['native_entries'] < report['compiled']
        # A valid integer prefix must retire before lookahead encounters an
        # unmapped next instruction. Speculative fetch must not raise early.
        _, report = run(image([0x91000400, 0x91000400]), expected=1, status='trap')  # ADD X0,X0,#1
        assert report['attempts'] == 3 and report['pc'] == 8 and report['address'] == 8
        # LDR X0,[X1],#8 at PC zero faults at an unmapped address, without
        # changing the destination or base. X1 is initialized by MOVZ first.
        _, report = run(image([0xd2880001, 0xf8408420]), expected=1, status='trap')  # X1=0x4000
        assert report['pc'] == 4 and report['address'] == 0x4000
        # STR XZR,[XZR] is not encodable (Rn=31 is SP); use zero in X1.
        _, report = run(image([0xd2800001, 0xf900003f]), expected=1, status='trap')
        assert report['pc'] == 4 and report['address'] == 0 and report['syndrome'] & (1 << 6)
        # ELF BSS is readable zero. LDR W0 at byte 20 reads zero-filled data;
        # the first three instructions select a successful exit service.
        run(image([0x100000a1, 0xb9400020, 0xd2800008, 0xd4000001], memory_bytes=24))
        # Adjacent data permissions can split one scalar transfer inside a host
        # page. LDR/STR X0,[X1],#8 must validate all eight bytes before any
        # destination, store or writeback effect; the reference catches partial
        # commits. ADR X1 selects the payload at byte 24, after six code words.
        # Include independent LDR/STR D0 post-index words. Split ELF ranges
        # must preserve the same all-bytes-before-effects rule for either bank.
        for transfer in (0xf8408420, 0xf8008420, 0xfc408420, 0xfc008420):
            split_data = image([0x100000c1, transfer, *exit_words, 0xd503201f,
                                0x55667788, 0x11223344])  # last two words are data
            struct.pack_into('<H', split_data, 56, 3)
            for index, (start, count, flags) in enumerate(((0, 24, 5), (24, 4, 6), (28, 4, 6))):
                struct.pack_into('<IIQQQQQQ', split_data, ELF_HEADER_BYTES + index * PROGRAM_HEADER_BYTES,
                                 1, flags, CODE_FILE_OFFSET + start, start, start, count, count, 1)
            run(split_data)
            # Deny reads in the load case, writes in the store case.
            denied_flags = 0 if transfer in (0xf8408420, 0xfc408420) else 4
            struct.pack_into('<I', split_data, ELF_HEADER_BYTES + 2 * PROGRAM_HEADER_BYTES + 4, denied_flags)
            _, report = run(split_data, expected=1, status='trap')
            assert report['pc'] == 4 and report['address'] == 28 and report['attempts'] == 2
        # ADR X1 chooses byte 24; LDP/STP D0,D7 or X0,X7,[X1],#16 spans two
        # independently authorized ELF ranges. Denying only the second element
        # must leave the first destination/store and address writeback intact.
        for transfer in (0x6cc11c20, 0x6c811c20, 0xa8c11c20, 0xa8811c20):
            split_pair = image([0x100000c1, transfer, *exit_words, 0xd503201f,
                                0x55667788, 0x11223344, 0x12345678, 0x87654321])
            struct.pack_into('<H', split_pair, 56, 3)
            for index, (start, count, flags) in enumerate(((0, 24, 5), (24, 8, 6), (32, 8, 6))):
                struct.pack_into('<IIQQQQQQ', split_pair, ELF_HEADER_BYTES + index * PROGRAM_HEADER_BYTES,
                                 1, flags, CODE_FILE_OFFSET + start, start, start, count, count, 1)
            run(split_pair)
            denied_flags = 0 if transfer in (0x6cc11c20, 0xa8c11c20) else 4
            struct.pack_into('<I', split_pair, ELF_HEADER_BYTES + 2 * PROGRAM_HEADER_BYTES + 4, denied_flags)
            _, report = run(split_pair, expected=1, status='trap')
            assert report['pc'] == 4 and report['address'] == 32 and report['attempts'] == 2
        # ADR X1 chooses aligned byte 32. Independent LDR/STR Q31 post16
        # and LDP/STP Q31,Q7 post32 span exact ELF ranges. Deny a high half
        # or either half of the second Q before any architectural side effect.
        for load, store, count in ((0x3cc1043f, 0x3c81043f, 16), (0xacc11c3f, 0xac811c3f, 32)):
            for transfer in (load, store):
                for allowed in range(8, count, 8):
                    split_q = image([0x10000101, transfer, *exit_words, *([0xd503201f] * 3),
                                     0x55667788, 0x11223344, 0x12345678, 0x87654321,
                                     0x11112222, 0x33334444, 0x55556666, 0x77778888])
                    struct.pack_into('<H', split_q, 56, 3)
                    ranges = ((0, 32, 5), (32, allowed, 6), (32 + allowed, count - allowed, 6))
                    for index, (start, size, flags) in enumerate(ranges):
                        struct.pack_into('<IIQQQQQQ', split_q, ELF_HEADER_BYTES + index * PROGRAM_HEADER_BYTES,
                                         1, flags, CODE_FILE_OFFSET + start, start, start, size, size, 1)
                    run(split_q)
                    denied_flags = 0 if transfer == load else 4
                    struct.pack_into('<I', split_q, ELF_HEADER_BYTES + 2 * PROGRAM_HEADER_BYTES + 4, denied_flags)
                    _, report = run(split_q, expected=1, status='trap')
                    assert report['pc'] == 4 and report['address'] == 32 + allowed and report['attempts'] == 2
        # Call a MOV X0,#1; RET function before patching its cached instruction
        # to MOV X0,#0 via STR W2,[X1]. Calling the same PC again must re-fetch.
        # ADR X1,target; BL target; MOVZ/MOVK W2; STR; BL; select exit; SVC.
        words = [0x10000101, 0x94000007, 0x52800002, 0x72ba5002, 0xb9000022,
                 0x94000003, 0xd2800008, 0xd4000001, 0xd2800020, 0xd65f03c0]
        run(image(words, flags=7))
        # BRK reports an architectural trap; unsupported guest ISA remains a
        # distinct implementation failure, even under permissive fallback.
        _, report = run(image([0xd4202460]), expected=1, status='trap')  # BRK #0x123
        assert report['syndrome'] >> 26 == 0x3c and report['pc'] == 0
        result = subprocess.run([binary, '--image', str(directory / 'fixture.elf'), '--backend', 'hvf'], capture_output=True)
        assert result.returncode == 2 and b'interp or jit' in result.stderr
        valid = image(exit_words)
        for offset, fmt, value in ((18, '<H', 62), (16, '<H', 3), (32, '<Q', (1 << 64)-1),
                                   (ELF_HEADER_BYTES, '<I', 3), (ELF_HEADER_BYTES+4, '<I', 4),
                                   (ELF_HEADER_BYTES+40, '<Q', (1 << 64)-1)):
            malformed = bytearray(valid)
            struct.pack_into(fmt, malformed, offset, value)
            path = directory / 'invalid.elf'
            path.write_bytes(malformed)
            result = subprocess.run([binary, '--image', str(path)], capture_output=True, timeout=10)
            assert result.returncode == 1 and not result.stdout and result.stderr, (offset, result)
    print('User ELF, ABI, limits, permissions, BSS, self-modification and malformed inputs passed')


if __name__ == '__main__':
    main()
