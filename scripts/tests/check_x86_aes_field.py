#!/usr/bin/env python3
from pathlib import Path
import re

AES_POLYNOMIAL = 0x11b
SUBFIELD_POLYNOMIAL = 0x13  # r^4+r+1, irreducible over GF(2).
TOWER_CONSTANT = 8  # r^3 has trace one, so t^2+t+r^3 is irreducible over GF(16).
SBOX = bytes.fromhex('''
63 7c 77 7b f2 6b 6f c5 30 01 67 2b fe d7 ab 76
ca 82 c9 7d fa 59 47 f0 ad d4 a2 af 9c a4 72 c0
b7 fd 93 26 36 3f f7 cc 34 a5 e5 f1 71 d8 31 15
04 c7 23 c3 18 96 05 9a 07 12 80 e2 eb 27 b2 75
09 83 2c 1a 1b 6e 5a a0 52 3b d6 b3 29 e3 2f 84
53 d1 00 ed 20 fc b1 5b 6a cb be 39 4a 4c 58 cf
d0 ef aa fb 43 4d 33 85 45 f9 02 7f 50 3c 9f a8
51 a3 40 8f 92 9d 38 f5 bc b6 da 21 10 ff f3 d2
cd 0c 13 ec 5f 97 44 17 c4 a7 7e 3d 64 5d 19 73
60 81 4f dc 22 2a 90 88 46 ee b8 14 de 5e 0b db
e0 32 3a 0a 49 06 24 5c c2 d3 ac 62 91 95 e4 79
e7 c8 37 6d 8d d5 4e a9 6c 56 f4 ea 65 7a ae 08
ba 78 25 2e 1c a6 b4 c6 e8 dd 74 1f 4b bd 8b 8a
70 3e b5 66 48 03 f6 0e 61 35 57 b9 86 c1 1d 9e
e1 f8 98 11 69 d9 8e 94 9b 1e 87 e9 ce 55 28 df
8c a1 89 0d bf e6 42 68 41 99 2d 0f b0 54 bb 16
''')


def multiply(left, right, polynomial=AES_POLYNOMIAL, degree=8):
    product = 0
    for bit in range(degree):
        if right & (1 << bit):
            product ^= left << bit
    for bit in range(2*degree-2, degree-1, -1):
        if product & (1 << bit):
            product ^= polynomial << (bit-degree)
    return product


def subfield(left, right):
    return multiply(left, right, SUBFIELD_POLYNOMIAL, 4)


def power(value, exponent):
    result = 1
    while exponent:
        if exponent & 1:
            result = multiply(result, value)
        value = multiply(value, value)
        exponent >>= 1
    return result


def affine(value):
    result = value ^ 0x63
    for shift in (1, 2, 3, 4):
        result ^= ((value << shift) | (value >> (8-shift))) & 255
    return result


def derive():
    # Choose the smallest byte-field roots to make the basis deterministic.
    r = next(value for value in range(256) if power(value, 4) ^ value ^ 1 == 0)
    sub_basis = [power(r, exponent) for exponent in range(4)]

    def linear(value, basis):
        result = 0
        for bit, column in enumerate(basis):
            if value & (1 << bit):
                result ^= column
        return result

    constant = linear(TOWER_CONSTANT, sub_basis)
    t = next(value for value in range(256) if multiply(value, value) ^ value ^ constant == 0)
    basis = sub_basis + [multiply(value, t) for value in sub_basis]
    forward = [linear(value, basis) for value in range(256)]
    assert len(set(forward)) == 256
    inverse = [forward.index(value) for value in range(256)]

    def rows(columns):
        return [sum(((value >> bit) & 1) << index for index, value in enumerate(columns)) for bit in range(8)]

    return r, t, forward, inverse, rows(basis), rows([inverse[1 << bit] for bit in range(8)])


def check():
    r, t, forward, inverse, from_tower, to_tower = derive()
    source = (Path(__file__).resolve().parents[2] / 'src/cpu/x86/aes_substitute.yugo').read_text()
    for name, expected in (('aes_to_tower', to_tower), ('aes_from_tower', from_tower)):
        encoded = re.search(rf'{name}: \[u64;8\] = \[([^]]+)\]', source)
        assert encoded and [int(value, 0) for value in encoded[1].split(',')] == expected, name
    for left in range(256):
        a, b = left & 15, left >> 4
        for right in range(256):
            c, d = right & 15, right >> 4
            # t^2=t+8 gives a quadratic extension of the 16-element field.
            bd = subfield(b, d)
            low = subfield(a, c) ^ subfield(TOWER_CONSTANT, bd)
            high = subfield(a, d) ^ subfield(b, c) ^ bd
            assert forward[low | (high << 4)] == multiply(forward[left], forward[right])
            assert forward[left ^ right] == forward[left] ^ forward[right]
        norm = subfield(a, a) ^ subfield(a, b) ^ subfield(TOWER_CONSTANT, subfield(b, b))
        reciprocal = next((n for n in range(1, 16) if subfield(n, norm) == 1), 0)
        inverted = subfield(a ^ b, reciprocal) | (subfield(b, reciprocal) << 4)
        assert forward[inverted] == power(forward[left], 254)
        assert affine(forward[inverted]) == SBOX[forward[left]]
        assert inverse[forward[left]] == left
    fixture = (Path(__file__).resolve().parents[2] / 'tests/support/x86_aes_fixture.yugo').read_text()
    table = re.search(r'forward_sbox: \[u8;256\] = \[([^]]+)\]', fixture, re.S)
    assert table and bytes(int(value, 0) for value in table[1].split(',') if value.strip()) == SBOX
    print(f'AES field: roots r={r:#x}, t={t:#x}; 65536 sums/products and all 256 inverses/S-box entries pass')


if __name__ == '__main__':
    check()
