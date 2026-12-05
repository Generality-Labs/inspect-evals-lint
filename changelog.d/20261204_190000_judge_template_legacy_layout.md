### Added

- `judge_template_legacy_layout` (IEBP020) flags a custom judge template that keeps the old `[BEGIN DATA]` / `***` model-graded layout, passed as `template=` to `model_graded_qa()` or `model_graded_fact()`, or formatted into a grader prompt in a scorer. The default templates are not flagged; on inspect_ai 0.3.289 or later, drop the custom template or wrap each field in `[BEGIN <FIELD> ({grader_nonce})]` ([#102](https://github.com/Generality-Labs/inspect-evals-lint/issues/102)).
