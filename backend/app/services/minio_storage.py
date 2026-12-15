import contextlib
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


def check_bucket_exists() -> bool:
    return get_health_client().bucket_exists(settings.minio_bucket)


def ensure_bucket() -> None:
    client = get_minio_client()
    bucket = settings.minio_bucket
    if not client.bucket_exists(bucket):
        client.make_bucket(bucket)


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
