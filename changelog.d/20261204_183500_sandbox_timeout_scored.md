### Added

- `sandbox_timeout_scored` (IEBP019) flags a scorer that catches a sandbox `exec()` timeout and turns it into a result without reading `reason`, so a stalled sandbox is scored as the model's failure. A handler that re-raises on `no_response` and `unknown`, a handler that always raises, and a call through `exec_with_time_budget()` pass. Warning severity: the sites in UKGovernmentBEIS/inspect_evals#2747 migrate one eval at a time ([#95](https://github.com/Generality-Labs/inspect-evals-lint/issues/95)).
