from __future__ import annotations

import gzip
import hashlib
import io
import json
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management.base import CommandError
from django.db import transaction
from django.http import Http404
from django.test import RequestFactory
from django.utils import timezone

from core import cache_epochs, native
from core.audit import canonical_audit_json, redact_and_normalize
from core.auth import LDAPBackend
from core.jobs import (
    HEAVY_JOB_TYPES,
    JOB_QUEUE_HEAVY,
    JOB_QUEUE_REALTIME,
    job_queue_for,
    purge_completed_jobs,
)
from core.management.commands.verify_audit import verify_chain
from core.media_response import serve_private_file
from core.models import AuditEvent, BackgroundJob, GovernanceSettings, JobQueue, JobStatus
from core.parsers import JSONObjectParser, load_bounded_json
from core.xml_safe import UnsafeXMLError, safe_xml_fromstring


@pytest.mark.django_db
def test_background_job_queue_routing_and_lease_renewal(settings):
    assert job_queue_for("export.generate") == JOB_QUEUE_HEAVY
    assert job_queue_for("notification.digest") == JOB_QUEUE_HEAVY
    assert job_queue_for("bpms.signal") == JOB_QUEUE_REALTIME
    assert "export.generate" in HEAVY_JOB_TYPES
    assert "notification.digest" in HEAVY_JOB_TYPES

    heavy, _ = BackgroundJob.enqueue("export.generate", {"export_id": "1"})
    realtime, _ = BackgroundJob.enqueue("bpms.signal", {"token_id": "2"})
    assert heavy.queue == JobQueue.HEAVY
    assert realtime.queue == JobQueue.REALTIME

    claimed_rt = BackgroundJob.claim("rt-worker", queues=[JobQueue.REALTIME])
    assert claimed_rt is not None and claimed_rt.pk == realtime.pk
    assert claimed_rt.heartbeat_at is None
    assert BackgroundJob.claim("rt-worker", queues=[JobQueue.REALTIME]) is None

    claimed_heavy = BackgroundJob.claim("heavy-worker", queues=[JobQueue.HEAVY])
    assert claimed_heavy is not None and claimed_heavy.pk == heavy.pk

    # Renewing the lease advances heartbeat_at without mutating claim-time locked_at.
    original_locked_at = claimed_heavy.locked_at
    expired_locked_at = timezone.now() - timedelta(seconds=settings.JOB_LOCK_TIMEOUT_SECONDS + 30)
    BackgroundJob.objects.filter(pk=claimed_heavy.pk).update(locked_at=expired_locked_at)
    claimed_heavy.locked_at = expired_locked_at
    assert claimed_heavy.renew_lease() is True
    claimed_heavy.refresh_from_db()
    assert claimed_heavy.locked_at == expired_locked_at
    assert claimed_heavy.heartbeat_at is not None
    assert claimed_heavy.heartbeat_at > original_locked_at - timedelta(seconds=5)
    # Active heartbeat prevents premature stale recovery even though locked_at is older than timeout.
    assert BackgroundJob.recover_stale() == 0

    # Once heartbeat_at itself ages past timeout, stale recovery reclaims the job.
    BackgroundJob.objects.filter(pk=claimed_heavy.pk).update(heartbeat_at=expired_locked_at)
    assert BackgroundJob.recover_stale() == 1
    # Stolen/reclaimed lease cannot be renewed by the previous attempt.
    assert claimed_heavy.renew_lease() is False


@pytest.mark.django_db
def test_purge_completed_jobs_removes_aged_non_bpms_only(settings):
    settings.JOB_RETENTION_DAYS = 14
    old = timezone.now() - timedelta(days=30)
    aged_ok = BackgroundJob.objects.create(
        job_type="export.generate", status=JobStatus.SUCCEEDED, finished_at=old
    )
    aged_bpms = BackgroundJob.objects.create(
        job_type="bpms.signal", status=JobStatus.SUCCEEDED, finished_at=old
    )
    recent_ok = BackgroundJob.objects.create(
        job_type="export.generate", status=JobStatus.SUCCEEDED, finished_at=timezone.now()
    )
    aged_dead = BackgroundJob.objects.create(
        job_type="export.generate", status=JobStatus.DEAD, finished_at=old
    )

    result = purge_completed_jobs({})
    assert result["deleted"] == 1
    assert not BackgroundJob.objects.filter(pk=aged_ok.pk).exists()
    assert BackgroundJob.objects.filter(pk=aged_bpms.pk).exists()
    assert BackgroundJob.objects.filter(pk=recent_ok.pk).exists()
    assert BackgroundJob.objects.filter(pk=aged_dead.pk).exists()


@pytest.mark.django_db
def test_glpi_transactional_lease_advisory_guard():
    from integrations.glpi import GLPIError
    from integrations.models import GLPIConnection
    from integrations.reconciliation import _portable_locks, advisory_guard

    conn = GLPIConnection.objects.create(
        name="Lease Test GLPI",
        base_url="https://glpi.example.invalid",
        version="10",
        api_version="v1",
    )
    with advisory_guard("sync", conn.pk, "already syncing") as token:
        assert token
        conn.refresh_from_db()
        assert conn.sync_lock_token == token
        assert conn.sync_locked_until is not None
        # Same-process mutex rejects re-entry.
        with pytest.raises(GLPIError, match="already syncing"):
            with advisory_guard("sync", conn.pk, "already syncing"):
                pass
        # Simulate a second worker process by bypassing the in-process mutex: the DB lease itself must reject.
        _portable_locks.clear()
        with pytest.raises(GLPIError, match="already syncing"):
            with advisory_guard("sync", conn.pk, "already syncing"):
                pass
    conn.refresh_from_db()
    assert conn.sync_lock_token == ""
    assert conn.sync_locked_until is None

    # Expired lease can be cleanly taken over, and an expired worker cannot clear the new holder's token.
    with advisory_guard("sync", conn.pk, "already syncing") as first_token:
        GLPIConnection.objects.filter(pk=conn.pk).update(
            sync_lock_token="newer-holder-token",
            sync_locked_until=timezone.now() + timedelta(seconds=300),
        )
        assert first_token != "newer-holder-token"
    conn.refresh_from_db()
    assert conn.sync_lock_token == "newer-holder-token"

    GLPIConnection.objects.filter(pk=conn.pk).update(
        sync_lock_token="stale-token",
        sync_locked_until=timezone.now() - timedelta(seconds=60),
    )
    with advisory_guard("sync", conn.pk, "already syncing") as takeover_token:
        conn.refresh_from_db()
        assert conn.sync_lock_token == takeover_token
        assert takeover_token not in {"", "stale-token"}


def test_serve_private_file_offload_modes(settings, tmp_path):
    rf = RequestFactory()
    request = rf.get("/download/")

    # 1. Local X-Accel-Redirect offload when MEDIA_X_ACCEL_PREFIX is set.
    settings.MEDIA_S3_BUCKET = ""
    settings.MEDIA_S3_PRESIGNED_REDIRECT = False
    settings.MEDIA_X_ACCEL_PREFIX = "/_protected_media"
    settings.MEDIA_ROOT = tmp_path
    storage = FileSystemStorage(location=str(tmp_path))
    saved_name = storage.save("exports/report 1#a.xlsx", ContentFile(b"PK\x03\x04dummy"))
    field_file = MagicMock()
    field_file.name = saved_name
    field_file.storage = storage
    resp = serve_private_file(
        request,
        field_file,
        filename="report.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert resp.status_code == 200
    assert resp["X-Accel-Redirect"].startswith("/_protected_media/exports/report")
    assert "#" not in resp["X-Accel-Redirect"] and "%23" in resp["X-Accel-Redirect"]
    assert resp["Cache-Control"] == "private, no-store"
    assert resp["X-Content-Type-Options"] == "nosniff"
    assert resp.content == b""

    # Reject path traversal and missing files before emitting X-Accel-Redirect.
    for bad_name in ("../secret.txt", "/etc/passwd", "a\\b.txt", "exports/missing.xlsx"):
        bad_field = MagicMock()
        bad_field.name = bad_name
        bad_field.storage = storage
        with pytest.raises(Http404):
            serve_private_file(request, bad_field, filename="x.bin")

    # 2. S3 302 presigned redirect only when MEDIA_S3_PRESIGNED_REDIRECT is explicitly enabled and no CSP is required.
    settings.MEDIA_S3_BUCKET = "govtic-private"
    s3_field = MagicMock()
    s3_field.name = "exports/report.xlsx"
    s3_storage = MagicMock()
    s3_storage.bucket_name = "govtic-private"
    s3_storage._normalize_name.return_value = "exports/report.xlsx"
    s3_storage.connection.meta.client.generate_presigned_url.return_value = (
        "https://s3.example.invalid/govtic-private/exports/report.xlsx?sig=abc"
    )
    s3_field.storage = s3_storage
    s3_field.open.side_effect = lambda mode="rb": io.BytesIO(b"proxied-bytes")

    # Opt-in disabled: streams through Django instead of redirecting browsers to an internal S3 endpoint.
    proxied = serve_private_file(request, s3_field, filename="report.xlsx", buffered_fallback=True)
    assert proxied.status_code == 200 and proxied.content == b"proxied-bytes"

    # Opt-in enabled without CSP: returns 302 with ResponseCacheControl.
    settings.MEDIA_S3_PRESIGNED_REDIRECT = True
    s3_resp = serve_private_file(
        request,
        s3_field,
        filename="report.xlsx",
        content_type="application/octet-stream",
    )
    assert s3_resp.status_code == 302
    assert s3_resp["Location"].startswith("https://s3.example.invalid/")
    assert s3_resp["Cache-Control"] == "private, no-store"
    assert s3_resp["Vary"] == "Cookie, Authorization"
    params = s3_storage.connection.meta.client.generate_presigned_url.call_args.kwargs["Params"]
    assert params["ResponseCacheControl"] == "private, no-store"

    # Opt-in enabled WITH CSP (HTML export): must stay proxied so CSP header is enforced on the payload.
    csp_resp = serve_private_file(
        request,
        s3_field,
        filename="report.html",
        content_type="text/html; charset=utf-8",
        csp="sandbox; default-src 'none'",
        buffered_fallback=True,
    )
    assert csp_resp.status_code == 200
    assert csp_resp["Content-Security-Policy"] == "sandbox; default-src 'none'"

    # 3. Direct streaming fallback when X-Accel prefix and S3 are disabled.
    settings.MEDIA_S3_BUCKET = ""
    settings.MEDIA_S3_PRESIGNED_REDIRECT = False
    settings.MEDIA_X_ACCEL_PREFIX = ""
    field_file.open.side_effect = lambda mode="rb": io.BytesIO(b"hello-world")
    fallback_resp = serve_private_file(
        request,
        field_file,
        filename="report.txt",
        content_type="text/plain",
        buffered_fallback=True,
    )
    assert fallback_resp.status_code == 200
    assert fallback_resp.content == b"hello-world"


@pytest.mark.django_db(transaction=True)
def test_cache_epochs_ttl_invalidation_and_generation_guard(settings):
    cache_epochs.clear_all()
    settings.CACHE_EPOCHS_TTL_SECONDS = 30.0
    calls = 0

    def load():
        nonlocal calls
        calls += 1
        return {"v": calls}

    assert cache_epochs.get_or_load("perf_test_ns", load) == {"v": 1}
    assert cache_epochs.get_or_load("perf_test_ns", load) == {"v": 1}
    assert calls == 1

    # Inside an atomic block, get_or_load bypasses the cache so uncommitted writes stay isolated.
    with transaction.atomic():
        assert cache_epochs.get_or_load("perf_test_ns", load) == {"v": 2}
    assert calls == 2

    # Concurrent invalidation while loader() runs must prevent backfilling stale data.
    def racing_load():
        cache_epochs.invalidate("perf_test_ns")
        return {"v": "stale"}

    cache_epochs.invalidate("perf_test_ns")
    assert cache_epochs.get_or_load("perf_test_ns", racing_load) == {"v": "stale"}
    assert cache_epochs.get_or_load("perf_test_ns", load) == {"v": 3}
    cache_epochs.clear_all()


@pytest.mark.django_db(transaction=True)
def test_monetary_locale_guard_does_not_leak_after_rollback(unit):
    from governance.models import Contract, Supplier

    GovernanceSettings.objects.update_or_create(singleton=1, defaults={"currency": "USD"})
    supplier = Supplier.objects.create(legal_name="Guard Rollback Supplier")
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            Contract.objects.create(
                number="RB-1",
                year=2026,
                supplier=supplier,
                unit=unit,
                object="Rolled back",
                current_value=Decimal("100.00"),
                current_end_date=timezone.localdate() + timedelta(days=30),
            )
            raise RuntimeError("force rollback")

    # Change currency after rollback; a subsequent atomic block must NOT reuse the rolled-back USD guard.
    GovernanceSettings.objects.filter(singleton=1).update(currency="BRL")
    with transaction.atomic():
        saved = Contract.objects.create(
            number="RB-2",
            year=2026,
            supplier=supplier,
            unit=unit,
            object="After rollback",
            current_value=Decimal("250.00"),
            current_end_date=timezone.localdate() + timedelta(days=30),
        )
    assert saved.pk is not None
    loaded = GovernanceSettings.load()
    loaded.alert_days.append(999)
    assert 999 not in GovernanceSettings.load().alert_days


@pytest.mark.django_db
def test_orjson_audit_canonical_hash_parity_and_incremental_verify(user_factory):
    samples = [
        ({"status": "ACTIVE", "count": 42, "api_secret": "shh", "nested": [1, True, None]}, True),
        ({"title": "Ação e Governança — 100% ✅", "amount": Decimal("123.45"), "ratio": 1e-5}, False),
        ({"ctrl": "line1\nline2\t\x7f", "big": 2**70}, False),
    ]
    for idx, (sample, expected_orjson_safe) in enumerate(samples):
        normalized, orjson_safe = redact_and_normalize(sample)
        assert orjson_safe is expected_orjson_safe
        expected = json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str).encode()
        actual = canonical_audit_json(normalized, orjson_safe=orjson_safe)
        assert actual == expected
        if idx == 0:
            assert "api_secret" in normalized and normalized["api_secret"] == "<protected: omitted>"

    actor = user_factory()
    ev1 = AuditEvent.append(
        action="PERF_TEST_ASCII",
        object_type="core.test",
        object_id="1",
        actor=actor,
        after={"status": "OK", "count": 10},
    )
    ev2 = AuditEvent.append(
        action="PERF_TEST_UTF8",
        object_type="core.test",
        object_id="2",
        actor=actor,
        after={"title": "Governança de TIC — 100% ✅", "float_val": 1e-5},
    )
    full = verify_chain()
    assert full["status"] == "ok" and full["head_id"] == ev2.pk

    # Incremental verification from ev1 verifies ev1's own payload digest and ev2.
    inc = verify_chain(from_id=ev1.pk, from_hash=ev1.entry_hash)
    assert inc["status"] == "ok"
    assert inc["count"] == 1
    assert inc["head_id"] == ev2.pk
    assert inc["head_hash"] == ev2.entry_hash

    with pytest.raises(CommandError, match="start checkpoint mismatch"):
        verify_chain(from_id=ev1.pk, from_hash="0" * 64)

    # Tampering with anchor payload while keeping entry_hash unchanged must fail incremental verification.
    with patch("core.management.commands.verify_audit._entry_digest_matches", return_value=False):
        with pytest.raises(CommandError, match="start checkpoint mismatch"):
            verify_chain(from_id=ev1.pk, from_hash=ev1.entry_hash)


def test_json_parsers_enforce_depth_and_object_root():
    assert load_bounded_json(b'\xef\xbb\xbf{"a": [1, 2, 3]}') == {"a": [1, 2, 3]}
    deep = "[" * 40 + "]" * 40
    with pytest.raises(ValueError, match="depth"):
        load_bounded_json(deep)
    very_deep = "[" * 1100 + "]" * 1100
    with pytest.raises(ValueError, match="depth"):
        load_bounded_json(very_deep)

    parser = JSONObjectParser()
    assert parser.parse(io.BytesIO(b'\xef\xbb\xbf{"ok": true}')) == {"ok": True}
    with pytest.raises(Exception, match="depth"):
        parser.parse(io.BytesIO(very_deep.encode()))
    with pytest.raises(Exception, match="JSON object"):
        parser.parse(io.BytesIO(b"[1, 2, 3]"))


@pytest.mark.parametrize("integer", [18446744073709551617, -9223372036854775809, 10**400])
def test_json_parsers_preserve_large_integer_tokens(integer):
    body = f'{{"id": {integer}}}'.encode()
    for parsed in (load_bounded_json(body), JSONObjectParser().parse(io.BytesIO(body))):
        assert type(parsed["id"]) is int
        assert parsed["id"] == integer


def test_stored_scf_bundle_revalidates_different_payload_bytes():
    from compliance.services.scf_references import _stored_bundle

    raw = b"{}"
    digest = hashlib.sha256(raw).hexdigest()
    compressed = gzip.compress(raw, mtime=0)
    assert _stored_bundle("2026.2", "", digest, digest, compressed, compressed)[1] == {}
    corrupted = compressed[:-1] + bytes([compressed[-1] ^ 1])
    with pytest.raises(ImproperlyConfigured, match="stored reference assets are invalid"):
        _stored_bundle("2026.2", "", digest, digest, corrupted, compressed)


def test_ldap_ad_objectguid_and_objectsid_formatting(settings):
    raw_guid = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff").bytes_le
    settings.LDAP_SUBJECT_ATTRIBUTE = "objectGUID"
    assert LDAPBackend._subject({"objectGUID": [raw_guid]}) == "{00112233-4455-6677-8899-aabbccddeeff}"
    settings.LDAP_SUBJECT_ATTRIBUTE = "entryUUID"
    raw_uuid = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff").bytes
    assert LDAPBackend._subject({"entryUUID": [raw_uuid]}) == "00112233-4455-6677-8899-aabbccddeeff"


def test_safe_xml_hardening_and_bpms_comments():
    root = safe_xml_fromstring('<root xmlns:a="urn:a"><a:item id="1">ok</a:item></root>')
    assert root.tag == "root"
    with pytest.raises(UnsafeXMLError):
        safe_xml_fromstring('<!DOCTYPE foo [<!ENTITY x "y">]><root/>')
    # UTF-16 DOCTYPE/ENTITY must also be rejected.
    utf16_dtd = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY x "y">]><root>&x;</root>'.encode(
            "utf-16"
        )
    )
    with pytest.raises(UnsafeXMLError):
        safe_xml_fromstring(utf16_dtd)
    # Latin-1 declared str must not produce mojibake when converted to UTF-8.
    latin1_str = '<?xml version="1.0" encoding="ISO-8859-1"?><root name="Ação"/>'
    assert safe_xml_fromstring(latin1_str).get("name") == "Ação"

    from governance.services import bpmn_ids, bpms_compile

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!-- BPMN top-level comment -->\n"
        '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" '
        'xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" '
        'xmlns:govtic="https://govtic.org/schema/bpmn/1.0">'
        '<bpmn:process id="Process_1" isExecutable="true">'
        "<!-- inner comment -->"
        '<bpmn:startEvent id="Start_1"><bpmn:outgoing>Flow_1</bpmn:outgoing></bpmn:startEvent>'
        '<bpmn:userTask id="Task_1" govtic:separateFrom="Start_1">'
        "<bpmn:incoming>Flow_1</bpmn:incoming></bpmn:userTask>"
        '<bpmn:sequenceFlow id="Flow_1" sourceRef="Start_1" targetRef="Task_1"/>'
        "</bpmn:process>"
        '<bpmndi:BPMNDiagram id="D1"><bpmndi:BPMNPlane id="PL1" bpmnElement="Process_1">'
        '<bpmndi:BPMNShape id="Task_1_shape" bpmnElement="Task_1"/>'
        "</bpmndi:BPMNPlane></bpmndi:BPMNDiagram>"
        "</bpmn:definitions>"
    )
    # Compiling BPMN with XML comments must not crash with AttributeError.
    parsed = bpms_compile._parse(xml)
    assert bpms_compile._name(parsed) == "definitions"
    assert bpms_compile.is_executable(xml) is True

    recoded, next_counter, id_map = bpmn_ids.assign(xml, counter=1, known=set())
    assert next_counter > 1
    assert "Task_1" in id_map and id_map["Task_1"].startswith("UT-")
    assert f'govtic:separateFrom="{id_map["Start_1"]}"' in recoded
    assert f'bpmnElement="{id_map["Task_1"]}"' in recoded
    assert f"<bpmn:incoming>{id_map['Flow_1']}</bpmn:incoming>" in recoded


def test_safe_pg_uuid_placeholder_and_param_parity():
    from django.db.models import Exists, OuterRef
    from django.db.models.fields.json import KeyTextTransform

    from work.models import Task
    from work.source_adapters import _SafePgUUID

    sub = Task.objects.filter(pk=_SafePgUUID(KeyTextTransform("subject", OuterRef("source_snapshot"))))
    qs = Task.objects.filter(Exists(sub))
    sql, params = qs.query.get_compiler("default").as_sql()
    assert sql.count("%s") == len(params)


@pytest.mark.django_db
def test_jsi18n_caches_only_the_version_matching_the_rendered_catalog(client):
    import re
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    page = client.get("/", HTTP_ACCEPT_LANGUAGE="pt-br")
    assert page.status_code == 200
    catalog_script = re.search(r'<script src="(/jsi18n/[^"]+)"></script>', page.content.decode())
    assert catalog_script is not None
    catalog_url = unescape(catalog_script[1])
    query = parse_qs(urlsplit(catalog_url).query)

    resp = client.get(catalog_url, HTTP_ACCEPT_LANGUAGE="en")
    assert resp.status_code == 200
    assert query["lang"] == [resp["Content-Language"].lower()] == ["pt-br"]
    assert query["v"] == [hashlib.sha256(resp.content).hexdigest()]
    assert "Cookie" not in resp.get("Vary", "")
    assert resp["Cache-Control"] == "public, max-age=86400, immutable"

    for url in (
        "/jsi18n/?lang=pt-br",
        "/jsi18n/?lang=pt-br&v=previous-release",
        f"{catalog_url}&source=portal",
        catalog_url.replace("lang=pt-br", "lang=PT-BR"),
    ):
        uncached = client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        assert uncached.content == resp.content
        assert uncached["Cache-Control"] == "private, no-cache"


def test_jsi18n_template_url_uses_default_language_without_active_translation(settings):
    from html import unescape

    from django.template import Context, Template
    from django.utils import translation

    from core.translation_catalog import JavaScriptCatalog

    settings.LANGUAGE_CODE = "es"
    with translation.override(None):
        url = unescape(Template("{% load igovmanager %}{% javascript_catalog_url %}").render(Context()))

    request = RequestFactory().get(url)
    response = JavaScriptCatalog.as_view()(request)
    assert request.GET["lang"] == response["Content-Language"] == "es"
    assert request.GET["v"] == hashlib.sha256(response.content).hexdigest()
    assert response["Cache-Control"] == "public, max-age=86400, immutable"


def test_native_bridge_error_mapping_and_security_scanners():
    fake_native = MagicMock()
    fake_native.inspect_pdf_bytes.side_effect = ValueError("ACTIVE_CONTENT")
    fake_native.inspect_office_zip.side_effect = ValueError("WORKSHEET_BOUNDS")
    with patch.object(native, "_native", fake_native):
        with pytest.raises(ValidationError, match="active content"):
            native.inspect_pdf_native(b"%PDF-1.7", strict_uri=False)
        with pytest.raises(ValidationError, match="dimensions"):
            native.inspect_office_native(b"PK\x03\x04", mode="scf_xlsx")

    # Verify fallback returns None cleanly when _native is absent.
    with patch.object(native, "_native", None):
        assert native.inspect_pdf_native(b"%PDF-1.7") is None
        assert native.inspect_office_native(b"PK", mode="scf_xlsx") is None
        assert native.parse_acquisition_csv_chunk_native(b"a;b\n1;2\n") is None
        assert native.classification_path_hash_native(["1", "2"]) is None

    # End-to-end verification of compiled Rust scanners when installed.
    if native.NATIVE_AVAILABLE:
        parts = ["10", "20", "Ação"]
        py_hash = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
        assert native.classification_path_hash_native(parts) == py_hash

        # PDF deeply nested container bomb must be rejected cleanly without crashing the process.
        pdf_bomb = b"%PDF-1.7\n1 0 obj\n" + b"[" * 500 + b"]" * 500 + b"\nendobj\n"
        with pytest.raises(ValidationError):
            native.inspect_pdf_native(pdf_bomb, strict_uri=False)

        # Office evidence bypass vectors (CDATA, entity-encoded attrs, nested tags, oversized <row r=...>).
        def _zip_bytes(members: dict[str, bytes]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for name, data in members.items():
                    zf.writestr(name, data)
            return buf.getvalue()

        cdata_xlsx = _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "xl/workbook.xml": b"<workbook/>",
                "xl/worksheets/sheet1.xml": b'<sheet><f><![CDATA[=cmd|"/C calc"!A0]]></f></sheet>',
            }
        )
        with pytest.raises(ValidationError):
            native.inspect_office_native(cdata_xlsx, mode="evidence_xlsx")

        entity_docx = _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b'<w:document><w:fldSimple w:instr="&#x44;DEAUTO calc"/></w:document>',
            }
        )
        with pytest.raises(ValidationError):
            native.inspect_office_native(entity_docx, mode="evidence_docx")

        entity_rels_docx = _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<w:document/>",
                "word/_rels/document.xml.rels": (
                    b'<Relationships><Relationship TargetMode="&#x45;xternal" Target="https://x"/></Relationships>'
                ),
            }
        )
        with pytest.raises(ValidationError):
            native.inspect_office_native(entity_rels_docx, mode="evidence_docx")

        oversized_row_scf = _zip_bytes(
            {
                "[Content_Types].xml": b"<Types/>",
                "xl/workbook.xml": b"<workbook/>",
                "xl/worksheets/sheet1.xml": b'<worksheet><sheetData><row r="1048576"><c><v>1</v></c></row></sheetData></worksheet>',
            }
        )
        with pytest.raises(ValidationError):
            native.inspect_office_native(oversized_row_scf, mode="scf_xlsx")


@pytest.mark.django_db
def test_export_request_uses_file_storage_with_backwards_compatible_content(user_factory):
    from governance.models import ExportFormat, ExportRequest

    user = user_factory()
    exp = ExportRequest.objects.create(requested_by=user, format=ExportFormat.CSV)
    exp.file.save("test_export.csv", ContentFile(b"a;b\n1;2\n"), save=True)
    exp.refresh_from_db()
    assert exp.legacy_content is None
    assert bytes(exp.content) == b"a;b\n1;2\n"
    assert exp.file.name.startswith("exports/")
    # Reassigning .content clears .file so reads reflect the newly assigned bytes.
    exp.content = b"override"
    assert exp.content == b"override"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", "<workbook/>")
    from compliance.services.scf_xlsx_guard import validate_safe_xlsx

    digest = validate_safe_xlsx(buf.getvalue(), filename="ok.xlsx")
    assert digest == hashlib.sha256(buf.getvalue()).hexdigest()
