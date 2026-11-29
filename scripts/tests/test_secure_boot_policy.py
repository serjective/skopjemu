#!/usr/bin/env python3
import struct
import unittest
import uuid
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from provision_secure_boot import hash_revocations
from build_secure_boot_fixture import signature_lists


class PolicyTests(unittest.TestCase):
    def test_architecture_filter_and_deduplication(self):
        selected = bytes(range(32))
        entry = {'hashType': 'SHA256', 'authenticodeHash': selected.hex()}
        document = {'images': {'aarch64': [entry, entry], 'x64': [
            {'hashType': 'SHA256', 'authenticodeHash': 'ff' * 32}]},
            'certificates': ['optional CA revocation'], 'svns': ['optional SVN']}
        encoded = hash_revocations(document, 'aarch64')
        self.assertEqual(encoded[:16], uuid.UUID('c1c41626-504c-4092-aca9-41f936934328').bytes_le)
        self.assertEqual(struct.unpack_from('<III', encoded, 16), (76, 0, 48))
        self.assertEqual(encoded[28:44], uuid.UUID('77fa9abd-0359-4d32-bd60-28f4e78f784b').bytes_le)
        self.assertEqual(encoded[44:], selected)

    def test_invalid_revocation_fails_instead_of_dropping_it(self):
        for entries in ([], [{'hashType': 'SHA1', 'authenticodeHash': 'aa' * 20}],
                        [{'hashType': 'SHA256', 'authenticodeHash': 'aa' * 31}]):
            with self.assertRaises(ValueError):
                hash_revocations({'images': {'aarch64': entries}}, 'aarch64')
        with self.assertRaises(KeyError):
            hash_revocations({'images': {'x64': []}}, 'aarch64')

    def test_owner_identity_is_not_a_fixture_default(self):
        owner = uuid.UUID('12345678-9abc-def0-1234-56789abcdef0')
        encoded = signature_lists([b'certificate'], owner=owner)
        self.assertEqual(encoded[:16], uuid.UUID('a5c059a1-94e4-4aa7-87b5-ab155c2bf072').bytes_le)
        self.assertEqual(struct.unpack_from('<III', encoded, 16), (55, 0, 27))
        self.assertEqual(encoded[28:44], owner.bytes_le)
        self.assertEqual(encoded[44:], b'certificate')


if __name__ == '__main__':
    unittest.main()
