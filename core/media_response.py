"""Centralized private media delivery via S3 presigned URLs, Nginx X-Accel-Redirect, or fallback."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from urllib.parse import quote

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.utils.http import content_disposition_header


def _is_s3_storage(storage) -> bool:
    return bool(getattr(settings, "MEDIA_S3_BUCKET", "")) and hasattr(storage, "bucket_name")


def _safe_relative_name(name: str) -> str:
    if not name or "\\" in name or name.startswith("/") or any(ord(ch) < 32 for ch in name):
        raise Http404("Invalid media path.")
    parts = PurePosixPath(name).parts
    if not parts or any(part in {"", ".", "..", "/"} for part in parts):
        raise Http404("Invalid media path.")
    return "/".join(parts)


def _apply_common_headers(
    response: HttpResponse,
    *,
    disposition: str,
    csp: str | None,
    cache_control: str,
) -> HttpResponse:
    response["Content-Disposition"] = disposition
    response["Cache-Control"] = cache_control
    response["X-Content-Type-Options"] = "nosniff"
    if csp:
        response["Content-Security-Policy"] = csp
    return response


def _normalized_s3_key(storage, name: str) -> str:
    normalize = getattr(storage, "_normalize_name", None)
    if callable(normalize):
        candidate = normalize(name)
        if isinstance(candidate, str) and candidate:
            return candidate
    return name


def serve_private_file(
    request: HttpRequest | None,
    field,
    *,
    filename: str,
    content_type: str = "application/octet-stream",
    inline: bool = False,
    csp: str | None = None,
    cache_control: str = "private, no-store",
    buffered_fallback: bool = False,
) -> HttpResponse:
    """Deliver an already-authorized private FileField/FieldFile.

    1. Opt-in browser-reachable S3 storage (MEDIA_S3_PRESIGNED_REDIRECT=True, no CSP override):
       returns a short-lived 302 presigned URL redirect.
    2. Local filesystem + MEDIA_X_ACCEL_PREFIX (verified inside MEDIA_ROOT): returns an empty
       200 with X-Accel-Redirect so Nginx streams via sendfile(2) without holding a Gunicorn thread.
    3. Dev/test/internal-S3 fallback: streams via FileResponse (or buffered HttpResponse when callers
       require synchronous response.content semantics).
    """
    if not field or not getattr(field, "name", ""):
        raise Http404("File not found.")
    disposition = content_disposition_header(not inline, filename)
    storage = field.storage

    # Never redirect to S3 when CSP enforcement is required (S3 cannot attach CSP headers),
    # or when presigned browser redirects are not explicitly enabled (internal/private-CA S3).
    if _is_s3_storage(storage) and getattr(settings, "MEDIA_S3_PRESIGNED_REDIRECT", False) and not csp:
        ttl = max(10, int(getattr(settings, "MEDIA_S3_PRESIGNED_URL_TTL", 60)))
        client = storage.connection.meta.client
        url = client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": settings.MEDIA_S3_BUCKET,
                "Key": _normalized_s3_key(storage, field.name),
                "ResponseContentDisposition": disposition,
                "ResponseContentType": content_type,
                "ResponseCacheControl": cache_control,
            },
            ExpiresIn=ttl,
        )
        response = HttpResponse(status=302)
        response["Location"] = url
        response["Cache-Control"] = cache_control
        response["X-Content-Type-Options"] = "nosniff"
        response["Vary"] = "Cookie, Authorization"
        return response

    accel_prefix = getattr(settings, "MEDIA_X_ACCEL_PREFIX", "").strip().rstrip("/")
    if accel_prefix and isinstance(storage, FileSystemStorage):
        relative = _safe_relative_name(field.name)
        media_root = Path(settings.MEDIA_ROOT).resolve()
        if Path(storage.location).resolve() == media_root:
            try:
                target = Path(storage.path(relative)).resolve()
            except Exception as exc:
                raise Http404("Invalid media path.") from exc
            if not target.is_relative_to(media_root) or not target.is_file():
                raise Http404("File not found.")
            response = HttpResponse(b"", status=200, content_type=content_type)
            response["X-Accel-Redirect"] = f"{accel_prefix}/{quote(relative, safe='/')}"
            return _apply_common_headers(
                response,
                disposition=disposition,
                csp=csp,
                cache_control=cache_control,
            )

    try:
        handle = field.open("rb")
    except FileNotFoundError as exc:
        raise Http404("File not found.") from exc

    if buffered_fallback:
        with handle:
            data = handle.read()
        response = HttpResponse(data, content_type=content_type)
        return _apply_common_headers(
            response,
            disposition=disposition,
            csp=csp,
            cache_control=cache_control,
        )

    response = FileResponse(
        handle,
        content_type=content_type,
        as_attachment=not inline,
        filename=filename,
    )
    return _apply_common_headers(
        response,
        disposition=disposition,
        csp=csp,
        cache_control=cache_control,
    )
