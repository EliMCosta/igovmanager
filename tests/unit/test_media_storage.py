import hashlib
import runpy
from unittest.mock import Mock

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import StorageHandler


@pytest.mark.parametrize("debug,acceptance", [(False, False), (False, True), (True, True)])
def test_s3_http_requires_debug(debug, acceptance, settings, monkeypatch):
    monkeypatch.setenv("DJANGO_DEBUG", str(debug).lower())
    monkeypatch.setenv("ACCEPTANCE_MODE", str(acceptance).lower())
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-media-database-password")
    monkeypatch.setenv("MEDIA_S3_BUCKET", "test-media")
    monkeypatch.setenv("MEDIA_S3_ENDPOINT_URL", "http://rustfs:9000")
    path = str(settings.BASE_DIR / "config/settings.py")
    if not debug:
        with pytest.raises(ImproperlyConfigured, match="MEDIA_S3_ENDPOINT_URL requires HTTPS"):
            runpy.run_path(path)
    else:
        config = runpy.run_path(path)
        assert config["STORAGES"]["default"]["OPTIONS"]["endpoint_url"] == "http://rustfs:9000"


@pytest.mark.parametrize(
    "bucket,endpoint",
    [("", "http://unused:9000"), ("test-media", ""), ("test-media", "https://rustfs.example")],
)
def test_production_media_storage_supports_local_aws_and_https(bucket, endpoint, settings, monkeypatch):
    monkeypatch.setenv("DJANGO_DEBUG", "false")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-media-database-password")
    monkeypatch.setenv("MEDIA_S3_BUCKET", bucket)
    monkeypatch.setenv("MEDIA_S3_ENDPOINT_URL", endpoint)
    config = runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))["STORAGES"]["default"]
    if bucket:
        assert config["BACKEND"] == "storages.backends.s3.S3Storage"
        assert config["OPTIONS"]["endpoint_url"] == (endpoint or None)
        assert config["OPTIONS"]["verify"] is not False
    else:
        assert config["BACKEND"] == "django.core.files.storage.FileSystemStorage"


def test_s3_ca_bundle_must_be_readable(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("DJANGO_DEBUG", "false")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-media-database-password")
    monkeypatch.setenv("MEDIA_S3_BUCKET", "test-media")
    monkeypatch.setenv("MEDIA_S3_ENDPOINT_URL", "https://rustfs.example")
    path = str(settings.BASE_DIR / "config/settings.py")
    monkeypatch.setenv("MEDIA_S3_CA_BUNDLE", str(tmp_path / "missing.pem"))
    with pytest.raises(ImproperlyConfigured, match="MEDIA_S3_CA_BUNDLE"):
        runpy.run_path(path)
    bundle = tmp_path / "ca.pem"
    bundle.write_text("certificate")
    monkeypatch.setenv("MEDIA_S3_CA_BUNDLE", str(bundle))
    assert runpy.run_path(path)["STORAGES"]["default"]["OPTIONS"]["verify"] == str(bundle)


@pytest.mark.parametrize("size", [1024 * 1024, 16 * 1024 * 1024])
def test_configured_s3_download_bounds_memory_and_preserves_content(size, settings, monkeypatch):
    monkeypatch.setenv("MEDIA_S3_BUCKET", "review-media")
    monkeypatch.setenv("MEDIA_S3_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("MEDIA_S3_SECRET_ACCESS_KEY", "test-secret-key")
    config = runpy.run_path(str(settings.BASE_DIR / "config/settings.py"))["STORAGES"]
    storage = StorageHandler(backends=config)["default"]
    # Replace only the network transport: exercise the configured S3 backend's
    # real open/read/spooling behavior, including the first one-byte read.
    chunk = b"x" * 65536
    expected = hashlib.sha256()

    def download(destination, **kwargs):
        for _ in range(size // len(chunk)):
            destination.write(chunk)
            expected.update(chunk)

    obj = Mock(content_length=size)
    obj.download_fileobj.side_effect = download
    storage._bucket = Mock()
    storage._bucket.Object.return_value = obj
    with storage.open("catalog.csv", "rb") as source:
        assert source.read(1) == b"x"
        assert 0 < storage.max_memory_size <= 8 * 1024 * 1024
        assert source.file._rolled == (size > storage.max_memory_size)
        source.seek(0)
        actual = hashlib.sha256()
        count = 0
        for content in iter(lambda: source.read(65536), b""):
            count += len(content)
            actual.update(content)
        assert count == size
        assert actual.digest() == expected.digest()
