import unittest
from unittest.mock import MagicMock

from jobs.endpoint_credentials import (
    decrypt_secret,
    encrypt_secret,
    redactor_for_api_key,
)


class EndpointCredentialTests(unittest.TestCase):
    master_key = "test-master-key-for-endpoint-credentials"

    def test_std1_round_trip_and_random_nonce(self):
        secret = "sk-test-1234567890-abcdef"
        blob1 = encrypt_secret(
            secret, submission_id=42, master_key=self.master_key
        )
        blob2 = encrypt_secret(
            secret, submission_id=42, master_key=self.master_key
        )
        self.assertTrue(blob1.startswith(b"STD1"))
        self.assertNotEqual(blob1, blob2)
        self.assertNotIn(secret.encode("utf-8"), blob1)
        self.assertEqual(
            decrypt_secret(
                blob1, submission_id=42, master_key=self.master_key
            ),
            secret,
        )
        self.assertEqual(
            decrypt_secret(
                memoryview(blob2),
                submission_id=42,
                master_key=self.master_key,
            ),
            secret,
        )

    def test_std1_unicode_secret_round_trip(self):
        secret = "sk-unicode-✓-ключ-long-" + ("x" * 100)
        blob = encrypt_secret(
            secret, submission_id=7, master_key=self.master_key
        )
        self.assertEqual(
            decrypt_secret(blob, submission_id=7, master_key=self.master_key),
            secret,
        )

    def test_std1_rejects_wrong_key_tampering_and_wrong_submission(self):
        blob = encrypt_secret(
            "sk-secret-value", submission_id=10, master_key=self.master_key
        )
        with self.assertRaises(ValueError):
            decrypt_secret(blob, submission_id=10, master_key="wrong-key")
        with self.assertRaises(ValueError):
            decrypt_secret(blob, submission_id=11, master_key=self.master_key)
        tampered = bytearray(blob)
        tampered[-1] ^= 0x01
        with self.assertRaises(ValueError):
            decrypt_secret(
                bytes(tampered),
                submission_id=10,
                master_key=self.master_key,
            )

    def test_kms1_round_trip_binds_submission_context(self):
        kms = MagicMock()
        kms.encrypt.return_value = {"CiphertextBlob": b"kms-cipher"}
        kms.decrypt.return_value = {"Plaintext": b"sk-from-kms"}

        blob = encrypt_secret(
            "sk-from-kms",
            submission_id=99,
            kms_key_id="alias/evalai-endpoint",
            kms_client=kms,
        )
        self.assertEqual(blob, b"KMS1kms-cipher")
        kms.encrypt.assert_called_once_with(
            KeyId="alias/evalai-endpoint",
            Plaintext=b"sk-from-kms",
            EncryptionContext={"submission_id": "99"},
        )

        result = decrypt_secret(blob, submission_id=99, kms_client=kms)
        self.assertEqual(result, "sk-from-kms")
        kms.decrypt.assert_called_once_with(
            CiphertextBlob=b"kms-cipher",
            EncryptionContext={"submission_id": "99"},
        )

    def test_rejects_invalid_inputs_and_unknown_prefix(self):
        with self.assertRaises(ValueError):
            encrypt_secret("", submission_id=1, master_key=self.master_key)
        with self.assertRaises(ValueError):
            encrypt_secret("sk-ok", submission_id=1, master_key="")
        with self.assertRaises(ValueError):
            decrypt_secret(
                b"BAD1payload", submission_id=1, master_key=self.master_key
            )
        with self.assertRaises(ValueError):
            decrypt_secret(
                b"STD1short", submission_id=1, master_key=self.master_key
            )

    def test_redactor_masks_raw_key_and_bearer_header(self):
        key = "sk-live-secret-token-xyz"
        redactor = redactor_for_api_key(key)
        cleaned = redactor("Error sending Authorization: Bearer " + key)
        self.assertNotIn(key, cleaned)
        raw_cleaned = redactor("upstream echoed " + key + " in body")
        self.assertNotIn(key, raw_cleaned)
        no_key_redactor = redactor_for_api_key(None)
        self.assertEqual(
            no_key_redactor("normal status 200"), "normal status 200"
        )
