"""Cloudflare R2 helpers for the blog cover images.

The object store credentials live in the backend, so the admin dashboard asks
this service to clean up a cover when a post is removed. Every call is best
effort: a missing bucket or an unreachable store must never keep the post
itself from being deleted.
"""

from __future__ import annotations

import structlog

from app.config import settings

log = structlog.get_logger(__name__)

COVER_PREFIX = "blog-covers"


def _client() -> object | None:
    """Build an S3 client for R2, or None when it is not configured."""
    if not (
        settings.r2_account_id
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
        and settings.r2_bucket_name
    ):
        return None
    try:
        import boto3
        from botocore.config import Config
    except ImportError:  # pragma: no cover - dependency guard
        log.warning("r2_client_unavailable")
        return None

    endpoint = (
        settings.r2_endpoint_url.strip()
        or f"https://{settings.r2_account_id}.r2.cloudflarestorage.com"
    )
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=settings.r2_access_key_id,
        aws_secret_access_key=settings.r2_secret_access_key,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


def delete_blog_cover(slug: str) -> bool:
    """Remove the stored cover image for a blog post.

    Returns True when the object was removed, False when there was nothing to
    remove or the store could not be reached.
    """
    clean = (slug or "").strip()
    if not clean or "/" in clean or ".." in clean:
        return False

    client = _client()
    if client is None:
        return False

    key = f"{COVER_PREFIX}/{clean}.jpg"
    try:
        client.delete_object(Bucket=settings.r2_bucket_name, Key=key)
    except Exception as exc:  # noqa: BLE001 - cleanup must never raise
        log.warning("r2_cover_delete_failed", key=key, error=str(exc))
        return False

    log.info("r2_cover_deleted", key=key)
    return True
