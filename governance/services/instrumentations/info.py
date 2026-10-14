"""Manage information and platform access (GOVTIC-7)."""

from dataclasses import dataclass

from django.utils.translation import gettext_lazy as _

from core.models import CapabilityCode
from governance.models import Publication
from governance.services.instrumentations.base import StateFlow, Tally, VolumeFlow


@dataclass(frozen=True, kw_only=True)
class PublicationFlow(StateFlow):
    """A publication has the unit of the resource it publishes."""

    def subject(self, event) -> dict | None:
        subject = super().subject(event)
        if subject is not None:
            from governance.services.publication import publication_unit_id

            # Plans (several covered units), suppliers and pages have no single unit: global readers only.
            record = Publication.objects.get(pk=event.object_id)
            subject["unit_id"] = publication_unit_id(record) or None
        return subject


# One execution per publication cycle: preparing again after a publication or withdrawal starts the next.
PUBLICATION = PublicationFlow(
    process_key="publication",
    model=Publication,
    activities={"DRAFT": "prepare", "RETURNED": "prepare", "REVIEW": "review"},
    ends={"PUBLISHED": ("PUBLISHED", "publish")},
    beyond=frozenset({"WITHDRAWN"}),  # withdrawing the public snapshot follows the publication
    start=frozenset({"DRAFT"}),
    rework=frozenset({"RETURNED"}),
    discard=frozenset({"DRAFT", "RETURNED"}),
    responsible={"prepare": "updated_by", "review": "reviewer"},
    unit_field="",  # resolved from the published resource
    roles=(
        CapabilityCode.PUBLICATIONS_PREPARE,
        CapabilityCode.PUBLICATIONS_REVIEW,
        CapabilityCode.PAGES_MANAGE,
        CapabilityCode.AUDIT_VIEW,
    ),
    rework_definition=_("A publication returned by its publisher to preparation."),
)


def _structure(object_type: str, *actions: str, unit_field: str = "") -> Tally:
    return Tally(
        task="identity-access-structure-1",
        object_type=object_type,
        actions=("CREATE", "UPDATE", "DELETE", *actions),
        unit_field=unit_field,
    )


M2M = ("M2M_ADD", "M2M_REMOVE", "M2M_CLEAR")

# Counts the model writes; the settings pages' own summary rows (object types such as "RoleAssignment")
# repeat them and are not read.
IDENTITY_ACCESS = VolumeFlow(
    process_key="identity-access",
    tallies=(
        _structure("core.organizationunit"),
        _structure("core.jobposition"),
        _structure("core.position", *M2M, unit_field="unit_id"),
        _structure("core.accessrole", *M2M),
        Tally(
            task="identity-access-structure-sod",
            object_type="core.segregationrule",
            actions=("CREATE", "UPDATE", "DELETE"),
            unit_field="",
        ),
        Tally(
            task="identity-access-assign-1",
            object_type="core.roleassignment",
            actions=("CREATE", "UPDATE"),
            where={"source": "LOCAL"},
        ),
        # Directory and position assignments are removed at their source, so a local removal is the review.
        Tally(
            task="identity-access-review-1",
            object_type="core.roleassignment",
            actions=("DELETE",),
            where={"source": "LOCAL"},
        ),
        Tally(
            task="identity-access-sync-directory",
            object_type="core.roleassignment",
            actions=("CREATE", "DELETE"),
            where={"source": "LDAP"},
        ),
        Tally(
            task="identity-access-sync-position",
            object_type="core.roleassignment",
            actions=("CREATE", "DELETE"),
            where={"source": "POSITION"},
        ),
        # The emergency configuration includes its MFA reset, which is not counted again.
        Tally(
            task="identity-access-authenticate-1",
            object_type="auth.user",
            actions=("MFA_TOTP_ENROLLED", "EMERGENCY_ADMIN_CONFIGURED"),
            unit_field="",
        ),
    ),
    roles=(
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        CapabilityCode.SETTINGS_USERS_MANAGE,
        CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
        CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
        CapabilityCode.SETTINGS_SOD_MANAGE,
        CapabilityCode.AUDIT_VIEW,
    ),
)

INSTRUMENTATIONS = (PUBLICATION, IDENTITY_ACCESS)

# Workflow -> why it is only partly observable (shown in the coverage matrix).
PARTIAL: dict = {
    "audit-inspection": _(
        "Selecting, inspecting and verifying the audit trail only read it, and the review conclusion is not "
        "recorded on the platform, so no operation of this workflow is observable."
    ),
}
