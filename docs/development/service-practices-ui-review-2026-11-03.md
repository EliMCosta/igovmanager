# Service-practice process review: form clarity

The form-label and related-record display changes in `service_management_views.edit` were compared with `service-practices` in the process catalog and with the `service-practices` and `service-practices-prepare` BPMN diagrams.

The form still applies the same create/update capability checks, visible-record querysets, unit limits, validation, and service calls. A deployment or test execution is named using records already visible to the actor; version details are shown only when that version is visible as well. No process step, performer, approval, or transition changed, so the diagrams remain applicable. Only the digest of the reviewed `edit` implementation was renewed.

Coverage: `tests/integration/test_appwide_service_forms.py` checks the labels and cross-unit restrictions; `tests/unit/test_process_reference_contract.py` checks the recorded process sources.
