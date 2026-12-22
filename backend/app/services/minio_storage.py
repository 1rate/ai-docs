import contextlib
from datetime import timedelta
from functools import lru_cache
from typing import BinaryIO, Optional

import urllib3
from minio import Minio
from minio.error import S3Error

from app.core.config import settings


@lru_cache
def get_minio_client() -> Minio:
    return Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=settings.minio_secure,
    )


@lru_cache
def get_health_client() -> Minio:
    # Separate client: bounded timeouts so a dead MinIO cannot pin an executor thread
    # for minio's default 300s while transfers keep their long timeouts.
    return Minio(
        settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=settings.minio_secure,
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=3, read=3),
        ),
    )


@lru_cache
def _presign_client() -> Minio:
    # Signed against the public endpoint: the signature host must match the request host.
    # Region is explicit: without it minio-py calls GET /<bucket>?location on the
    # public endpoint, which the API container cannot reach (it is the browser's address).
    return Minio(
        settings.minio_public_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=settings.minio_public_secure,
        region=settings.minio_region,
    )


def presigned_get_url(storage_key: str, expires_minutes: int) -> str:
    return _presign_client().presigned_get_object(
        settings.minio_bucket,
        storage_key,
        expires=timedelta(minutes=expires_minutes),
    )


def check_bucket_exists() -> bool:
    return get_health_client().bucket_exists(settings.minio_bucket)


_bucket_ready = False


def ensure_bucket() -> None:
    # Checked once per process: every upload hitting bucket_exists adds a round
    # trip and a failure mode for a bucket that rarely changes at runtime.
    global _bucket_ready
    if _bucket_ready:
        return
    client = get_minio_client()
    bucket = settings.minio_bucket
    if not client.bucket_exists(bucket):
        try:
            client.make_bucket(bucket)
        except S3Error as exc:
            if exc.code != "BucketAlreadyOwnedByYou":
                raise
    _bucket_ready = True


def upload_file(
    *,
    storage_key: str,
    data: BinaryIO,
    length: int,
    content_type: Optional[str],
) -> None:
    ensure_bucket()
    get_minio_client().put_object(
        settings.minio_bucket,
        storage_key,
        data,
        length=length,
        content_type=content_type or "application/octet-stream",
    )


def delete_file(storage_key: str) -> None:
    client = get_minio_client()
    with contextlib.suppress(S3Error):
        client.remove_object(settings.minio_bucket, storage_key)


def download_file(storage_key: str) -> bytes:
    client = get_minio_client()
    response = client.get_object(settings.minio_bucket, storage_key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()
