# Verification (roadmap 5.9)

Code: `backend/orchestrator/verification.py`; run by `TaskContext.finish` → `_verify` (`context/manager.py`). The verifier's own tool runs go through `_SelfValidation`.

A run the model reports as done ends in `verifying`. The verifier then reads the execution ledger and, where useful, runs read-only tools itself. Its verdict, with the evidence for each check, sets the final state. The model's own description of what it did is never evidence.

## Verdicts

| Verdict | When | Final state |
|---|---|---|
| `verified` | every check passed | `completed` |
| `partially_verified` | no check failed, but some could not be made (for example, no validator could run) | `partially_completed` |
| `verification_failed` | a check failed | `partially_completed` |
| `verification_unavailable` | nothing checkable: a plain answer with no planned tool work | `completed` |

The verdict, with every check (kind, target, status, execution ids used as evidence, short detail), is in the `verification` task event. `completion.verification` in the SSE `complete` event carries the verdict.

## Checks

| Kind | Evidence | Fails when |
|---|---|---|
| `plan_step` | completed executions of each planned tool step | a planned step has no completed call |
| `spreadsheet` | the last `validate_excel_workbook` result for the workbook that counts (the ones the answer names, else the last created). If the model did not validate, **SOLOMON runs the validation itself**, through the ledger (`verify_…` call ids, a `verification_run` event) | the validator's `status` is `failed`. The validator's result is read, not only whether its call succeeded, which 5.5 got wrong. A validation refused by approval or policy counts as unavailable |
| `spreadsheet_values` | SOLOMON reads the workbook back with `read_excel_workbook` (document inspection) and compares its numbers with the results of the task's calculation tools (`ToolSpec.evidence_fields`: `average`, `area`, `fahrenheit`) | a computed value is not in the workbook (±0.005, so values rounded to two decimals pass) |
| `answer_reference` | workbook ids in the answer | the answer names a workbook this task did not create |
| `answer_claim` | the answer says it was validated | no passing validation exists ("could not be validated" is not a claim) |

The master prompt's other kinds are declared in `verification.VERIFIERS`:
- **schema:** the executor enforces input schemas and JSON output at every call.
- **file, program tests, documents, browser, visual:** unavailable until the tools exist (Phase 6+). A task that needs them gets no check, so it never shows as verified on false grounds.

## Verified

- Tests:
  - `tests/unit/test_verification.py` (17):
    - each verdict;
    - the validator's result rather than its call status;
    - SOLOMON's own validation;
    - which workbook counts;
    - foreign references;
    - claims, including honest negation;
    - refused validations;
    - value consistency, including rounded and formula values;
    - read-back unavailable.
  - `tests/integration/test_verification_api.py`:
    - an unvalidated workbook is validated by SOLOMON and verified;
    - a failing validation plus a false claim ends `partially_completed`;
    - right and wrong computed values in the workbook.
  - Full suite: 1318 passed, 4 skipped.
- Live, Qwen3.5-4B, 8-set report task, 4 runs, compared with the independent e2e judge:

  | Run | Judge | Verifier | Final state |
  |---|---|---|---|
  | 94 | workbook right | verified | `completed` |
  | 95 | wrong | 3 of 8 averages missing from the workbook | `partially_completed` |
  | 96 | wrong | 8 of 8 missing: the model's second workbook has an empty average column | `partially_completed` |
  | 93 | wrong | verified | `completed` |

  - **Run 93:** all 8 averages are in the workbook, but the model added a stray row `1, 2, 3, 4, 5`. The verifier checks that computed values are present, not that nothing else is there.
  - **Create only.** In a separate run the model only created a workbook. SOLOMON validated it itself (`verification_run`), and the task ended `verified` / `completed`.
  - Before 5.9, runs 95 and 96 would have ended `completed`.

## Limits

- Extra or mislabelled rows are not detected: no general rule can tell which numbers a workbook must not contain. TD-28 stays open for the model's row errors.
- The read-back preview covers 20 rows × 12 columns per sheet. Computed values beyond it are reported as missing.
- A failed verification is reported, not corrected: there is no automatic correction turn (ERROR_RECOVERY.md).
