# Process review after the clean-instance form corrections

Reviewed process: `identity-access` (GOVTIC-7.2.1), including the assignment and validation activities.

The `role_assignment_edit` change preserves the persisted user when opening an existing local assignment. The optional `?user=` prefill remains limited to creation. This corrects form initialization; it introduces no new actor, decision, state transition, or authorization path.

The implementation still requires the access-assignment capability and create/update authorization, refuses local edits to LDAP/position-derived assignments, validates the form and model, saves atomically, and records the assignment's user, role and unit in the audit event. These controls remain consistent with `identity-access-assign.bpmn` and `identity-access-validate.bpmn`, including unit scope and segregation validation. The diagrams need no semantic change.

Evidence: `tests/integration/test_clean_journey_form_corrections.py::test_edit_assignment_keeps_user_and_refuses_missing_user` and clean-journey retest captures 002–012 show preservation of the user, updates of unit scope, and denied operations for the scoped reader. Only the two affected source digests are renewed in `reviewed_sources.json`.
