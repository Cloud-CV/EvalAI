"""Encryption and lifecycle helpers for ephemeral endpoint API credentials."""

import hashlib
import hmac
import os
import secrets
from datetime import timedelta

from evalai.worker_logs import WorkerLogRedactor

DEFAULT_CREDENTIAL_TTL_SECONDS = 24 * 60 * 60
_STD_PREFIX = b"STD1"
_KMS_PREFIX = b"KMS1"
_NONCE_LEN = 16
_TAG_LEN = 32
_HEADER_LEN = len(_STD_PREFIX) + _NONCE_LEN + _TAG_LEN


def _derive_keys(master_key):
    if not isinstance(master_key, (str, bytes)) or not master_key:
        raise ValueError("Encryption master key must be non-empty")
    key_bytes = (
        master_key.encode("utf-8")
        if isinstance(master_key, str)
        else master_key
    )
    prk = hmac.new(
        b"evalai-endpoint-credential-v1", key_bytes, hashlib.sha256
    ).digest()
    enc_key = hmac.new(prk, b"enc", hashlib.sha256).digest()
    mac_key = hmac.new(prk, b"mac", hashlib.sha256).digest()
    return enc_key, mac_key


def _xor_keystream(enc_key, nonce, data):
    out = bytearray(len(data))
    block_size = hashlib.sha256().digest_size
    offset = 0
    counter = 0
    while offset < len(data):
        stream = hmac.new(
            enc_key,
            nonce + counter.to_bytes(4, "big"),
            hashlib.sha256,
        ).digest()
        chunk = data[offset : offset + block_size]
        for idx, byte in enumerate(chunk):
            out[offset + idx] = byte ^ stream[idx]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def _mac_payload(mac_key, submission_id, nonce, ciphertext):
    aad = str(submission_id).encode("utf-8")
    return hmac.new(
        mac_key,
        _STD_PREFIX + aad + b"\x00" + nonce + ciphertext,
        hashlib.sha256,
    ).digest()


def encrypt_secret(
    plaintext,
    *,
    submission_id,
    master_key=None,
    kms_key_id=None,
    kms_client=None,
):
    """Encrypt a participant API key bound to submission_id."""
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("API key must be a non-empty string")
    raw = plaintext.encode("utf-8")

    if kms_key_id:
        if kms_client is None:
            import boto3

            kms_client = boto3.client("kms")
        response = kms_client.encrypt(
            KeyId=kms_key_id,
            Plaintext=raw,
            EncryptionContext={"submission_id": str(submission_id)},
        )
        return _KMS_PREFIX + response["CiphertextBlob"]

    enc_key, mac_key = _derive_keys(master_key)
    nonce = secrets.token_bytes(_NONCE_LEN)
    encrypted = _xor_keystream(enc_key, nonce, raw)
    tag = _mac_payload(mac_key, submission_id, nonce, encrypted)
    return _STD_PREFIX + nonce + tag + encrypted


def decrypt_secret(blob, *, submission_id, master_key=None, kms_client=None):
    """Decrypt a credential blob bound to submission_id."""
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    if not isinstance(blob, (bytes, bytearray)):
        raise ValueError("Encrypted credential must be bytes")
    data = bytes(blob)

    if data.startswith(_KMS_PREFIX):
        if kms_client is None:
            import boto3

            kms_client = boto3.client("kms")
        response = kms_client.decrypt(
            CiphertextBlob=data[len(_KMS_PREFIX) :],
            EncryptionContext={"submission_id": str(submission_id)},
        )
        return response["Plaintext"].decode("utf-8")

    if not data.startswith(_STD_PREFIX) or len(data) < _HEADER_LEN:
        raise ValueError("Unsupported or truncated encrypted credential")

    enc_key, mac_key = _derive_keys(master_key)
    nonce_start = len(_STD_PREFIX)
    tag_start = nonce_start + _NONCE_LEN
    nonce = data[nonce_start:tag_start]
    tag = data[tag_start:_HEADER_LEN]
    encrypted = data[_HEADER_LEN:]

    expected = _mac_payload(mac_key, submission_id, nonce, encrypted)
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Encrypted credential integrity check failed")

    plaintext = _xor_keystream(enc_key, nonce, encrypted)
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Decrypted credential is not valid UTF-8") from exc


def redactor_for_api_key(api_key):
    """Return a WorkerLogRedactor covering api_key and its Bearer header."""
    if isinstance(api_key, str) and api_key.strip():
        return WorkerLogRedactor([api_key, "Bearer " + api_key])
    return WorkerLogRedactor()


def _crypto_settings():
    from django.conf import settings

    kms_key_id = getattr(
        settings, "ENDPOINT_EVAL_KMS_KEY_ID", None
    ) or os.environ.get("ENDPOINT_EVAL_KMS_KEY_ID")
    master_key = (
        getattr(settings, "ENDPOINT_EVAL_ENCRYPTION_KEY", None)
        or os.environ.get("ENDPOINT_EVAL_ENCRYPTION_KEY")
        or getattr(settings, "SECRET_KEY", None)
    )
    return kms_key_id, master_key


def store_endpoint_credential(
    submission,
    api_key,
    *,
    ttl_seconds=DEFAULT_CREDENTIAL_TTL_SECONDS,
):
    """Encrypt and store an ephemeral API key for a submission."""
    if not api_key:
        return None
    from django.db import transaction
    from django.utils import timezone

    from .models import (
        TERMINAL_SUBMISSION_STATUSES,
        Submission,
        SubmissionEndpointCredential,
    )

    kms_key_id, master_key = _crypto_settings()
    ciphertext = encrypt_secret(
        api_key,
        submission_id=submission.pk,
        master_key=master_key,
        kms_key_id=kms_key_id,
    )
    expires_at = timezone.now() + timedelta(seconds=ttl_seconds)
    with transaction.atomic():
        current_status = (
            Submission.objects.select_for_update()
            .filter(pk=submission.pk)
            .values_list("status", flat=True)
            .first()
        )
        if current_status is None or current_status in (
            TERMINAL_SUBMISSION_STATUSES
        ):
            return None
        credential, _ = SubmissionEndpointCredential.objects.update_or_create(
            submission=submission,
            defaults={
                "ciphertext": ciphertext,
                "expires_at": expires_at,
            },
        )
    return credential


def load_endpoint_credential(submission):
    """Load and decrypt the submission API key, or None if missing/expired."""
    from django.utils import timezone

    from .models import SubmissionEndpointCredential

    credential = SubmissionEndpointCredential.objects.filter(
        submission_id=submission.pk
    ).first()
    if credential is None:
        return None
    if credential.expires_at <= timezone.now():
        credential.delete()
        return None
    _, master_key = _crypto_settings()
    return decrypt_secret(
        credential.ciphertext,
        submission_id=submission.pk,
        master_key=master_key,
    )


def purge_endpoint_credential(submission_id):
    """Delete any stored ephemeral credential for submission_id."""
    from .models import SubmissionEndpointCredential

    deleted, _ = SubmissionEndpointCredential.objects.filter(
        submission_id=submission_id
    ).delete()
    return deleted


def purge_expired_endpoint_credentials(now=None):
    """Delete expired credentials and those belonging to terminal runs."""
    from django.db.models import Q
    from django.utils import timezone

    from .models import (
        TERMINAL_SUBMISSION_STATUSES,
        SubmissionEndpointCredential,
    )

    cutoff = timezone.now() if now is None else now
    deleted, _ = SubmissionEndpointCredential.objects.filter(
        Q(expires_at__lte=cutoff)
        | Q(submission__status__in=TERMINAL_SUBMISSION_STATUSES)
    ).delete()
    return deleted
