"""Check private artifacts and deliver exactly the verified bytes."""

import hashlib
import tempfile
from functools import wraps

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from core.security_events import security_event


def verified_artifact(version, *, actor=None, request=None, automatic=False):
    artifact = version.guiding_revision if version.guiding_revision_id else version
    if not artifact.file:
        if automatic and artifact.url:
            raise ValidationError(gettext("Automatic delivery requires an uploaded, verified artifact."))
        return None
    expected = artifact.source_sha256 if version.guiding_revision_id else artifact.sha256
    return verified_file(artifact, expected=expected, actor=actor, request=request)


def verified_file(artifact, *, expected, actor=None, request=None):
    """Snapshot an already-authorized artifact and verify its stored content digest."""
    snapshot = tempfile.TemporaryFile(mode="w+b")
    digest, size = hashlib.sha256(), 0
    try:
        with artifact.file.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                size += len(chunk)
                if size > artifact.size:
                    raise ValueError("artifact size")
                digest.update(chunk)
                snapshot.write(chunk)
        if size != artifact.size or not expected or digest.hexdigest() != expected:
            raise ValueError("artifact digest")
        snapshot.seek(0)
        return snapshot
    except (OSError, ValueError) as exc:
        snapshot.close()
        security_event(
            "ARTIFACT_INTEGRITY_FAILED",
            request=request,
            actor=actor,
            reason="digest_or_size_mismatch",
            status=409,
            audit=True,
        )
        raise ArtifactIntegrityError("Artifact integrity verification failed.") from exc
    except BaseException:
        snapshot.close()
        raise


class ArtifactIntegrityError(ValidationError):
    pass


def check_artifact(version, *, actor=None, automatic=False):
    snapshot = verified_artifact(version, actor=actor, automatic=automatic)
    if snapshot:
        snapshot.close()


def audit_artifact_failures(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ArtifactIntegrityError:
            # The service transaction has rolled back; persist the security signal now.
            from core.models import AuditEvent

            actor = kwargs.get("actor")
            if actor:
                AuditEvent.append(
                    action="ARTIFACT_INTEGRITY_FAILED",
                    object_type="auth.user",
                    object_id=str(actor.pk),
                    actor=actor,
                    metadata={"reason": "digest_or_size_mismatch"},
                )
            raise

    return run
