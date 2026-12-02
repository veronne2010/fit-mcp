"""Private Neon Object Storage adapter (S3-compatible).

All credentials are read from server-side environment variables. Never expose
AWS_SECRET_ACCESS_KEY or the S3 client to browser code.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

_BUCKET_ENV = "FITWX_STORAGE_BUCKET"
_REQUIRED_ENV = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_ENDPOINT_URL_S3",
    "AWS_REGION",
)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Variabile d'ambiente mancante: {name}")
    return value


def _bucket() -> str:
    # The bucket is intentionally configurable, but defaults to the bucket
    # selected for this FitWxMCP deployment.
    return os.getenv(_BUCKET_ENV, "fitmcp-files").strip()


def _validate_key(key: str) -> str:
    if not isinstance(key, str):
        raise TypeError("La object key deve essere una stringa")
    key = key.strip("/")
    if not key or len(key.encode("utf-8")) > 1024:
        raise ValueError("Object key vuota o troppo lunga")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise ValueError("Object key contenente caratteri di controllo")
    if any(part in {".", ".."} for part in key.split("/")):
        raise ValueError("Object key non valida")
    return key


@lru_cache(maxsize=1)
def _client():
    missing = [name for name in _REQUIRED_ENV if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError("Configurazione Neon Object Storage incompleta: " + ", ".join(missing))
    return boto3.client(
        "s3",
        endpoint_url=_required("AWS_ENDPOINT_URL_S3"),
        region_name=_required("AWS_REGION"),
        aws_access_key_id=_required("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=_required("AWS_SECRET_ACCESS_KEY"),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=5,
            read_timeout=30,
        ),
    )


def upload_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Upload bytes to the private bucket and return the stored object key."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("data deve essere bytes")
    key = _validate_key(key)
    _client().put_object(
        Bucket=_bucket(),
        Key=key,
        Body=bytes(data),
        ContentType=content_type,
    )
    return key


def upload_fileobj(key: str, fileobj: BinaryIO, content_type: str = "application/octet-stream") -> str:
    """Stream a binary file-like object into the private bucket."""
    key = _validate_key(key)
    _client().upload_fileobj(
        fileobj,
        _bucket(),
        key,
        ExtraArgs={"ContentType": content_type},
    )
    return key


def download_bytes(key: str) -> bytes:
    """Download an object. Raises FileNotFoundError when it does not exist."""
    key = _validate_key(key)
    try:
        response = _client().get_object(Bucket=_bucket(), Key=key)
        return response["Body"].read()
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"NoSuchKey", "NotFound", "404"} or status == 404:
            raise FileNotFoundError(key) from exc
        raise


def delete_object(key: str) -> None:
    """Delete an object from the private bucket."""
    _client().delete_object(Bucket=_bucket(), Key=_validate_key(key))


def object_exists(key: str) -> bool:
    """Return False only when the object is absent; propagate other errors."""
    key = _validate_key(key)
    try:
        _client().head_object(Bucket=_bucket(), Key=key)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"NoSuchKey", "NotFound", "404"} or status == 404:
            return False
        raise


def presigned_download_url(key: str, expires_in: int = 300) -> str:
    """Create a short-lived URL for an authenticated UI download."""
    key = _validate_key(key)
    if not 30 <= int(expires_in) <= 3600:
        raise ValueError("expires_in deve essere compreso tra 30 e 3600 secondi")
    return _client().generate_presigned_url(
        "get_object",
        Params={"Bucket": _bucket(), "Key": key},
        ExpiresIn=int(expires_in),
    )


def reset_client_for_tests() -> None:
    """Clear the cached client; intended for tests only."""
    _client.cache_clear()
