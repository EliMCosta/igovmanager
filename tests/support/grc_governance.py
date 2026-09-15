from __future__ import annotations

import hashlib
from datetime import timedelta
from io import BytesIO

from django.utils import timezone
from pypdf import PdfWriter

from compliance.models import (
    ControlCadence,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from governance.models import (
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
)
from tests.support.planning_helpers import plan_execution as plan_execution


def _catalog(user, suffix="1"):
    release = SCFCatalogRelease.objects.create(
        version=f"2026.{suffix}",
        source_hash=suffix.zfill(64),
        source_name="scf.csv",
        imported_by=user,
        summary={},
    )
    domain = SCFDomain.objects.create(
        release=release,
        code="GOV",
        name="Governança",
        sort_order=1,
    )
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Governança de segurança e resiliência",
        description="Definir responsabilidades.",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="As responsabilidades estão definidas?",
        weight=5,
        maturity_criteria={str(level): f"Nível {level}" for level in range(6)},
        content_hash=suffix.rjust(64, "f"),
    )
    return release, control


def _draft_revision(document, release, control, creator, *, number=1, title="Política GRC"):
    url = f"https://example.gov/normativo/{number}"
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=number,
        title=title,
        summary="Diretrizes de governança, riscos e conformidade.",
        issuer="Autoridade pública",
        reference=f"POL-{number}",
        jurisdiction="Brasil",
        published_on=timezone.localdate(),
        effective_from=timezone.localdate(),
        effective_to=timezone.localdate() + timedelta(days=365),
        next_review=timezone.localdate() + timedelta(days=10),
        catalog_release=release,
        source_kind=GuidingDocumentSourceKind.LINK,
        url=url,
        mime_type="text/uri-list",
        source_sha256=hashlib.sha256(url.encode()).hexdigest(),
        created_by=creator,
    )
    revision.controls.add(control)
    return revision


def _passive_pdf_bytes():
    output = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    return output.getvalue()


def _active_pdf_bytes():
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /OpenAction 4 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
        b"<< /S /Java#53cript /JS (app.alert\\(1\\)) >>",
    ]
    content = bytearray(b"%PDF-1.7\n")
    offsets = [0]
    for index, value in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{index} 0 obj\n".encode())
        content.extend(value)
        content.extend(b"\nendobj\n")
    xref_offset = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(content)
