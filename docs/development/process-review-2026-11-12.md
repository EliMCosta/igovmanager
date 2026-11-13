# Process review — 2026-11-12

Compared the staged implementation with the catalog tasks and BPMN for the seven
processes flagged by `test_implementation_changes_require_process_review`.

| Processes | Implementation change | Process consequence |
| --- | --- | --- |
| Planning foundation, strategic plan, tactical plan | `_clone_row` preserves previously accepted rows when copying a cycle or revision. | Preparation continues to copy content; submission and decision gates are unchanged. |
| Planning monitoring | Existing indicator measurements are selected through the actor's authorized unit scope. | The same contributor records evidence; inaccessible measurements cannot be linked. No new workflow branch. |
| Identity and access | Stable list ordering and validation of unit-filter identifiers. | Organizational maintenance and role-assignment steps are unchanged. |
| Compliance baseline | Activation and discard return outstanding procedure reviews on superseded baselines and cancel their review tasks. | Added this automatic consequence to the activation/discard task instructions and their BPMN documentation. Restored the program write boundary on discard; the internal return helper executes under the caller's locks and transaction. |
| Control test procedures | Draft creation rejects superseded baselines and validates executor eligibility and model constraints. | Clarified the draft task's prerequisites. Independent review and approval remain required. |

Updated the affected task/activity descriptions in English, Portuguese and Spanish,
and regenerated the five affected process/activity diagrams. Recorded source digests
only after this comparison. Existing diagram parity and process integration tests
remain the validation gates.
