### Added

- `fallback_zero_without_reason` (IEBP021) flags a literal zero returned on a fallback path in scorer code (inside an `except` handler or an emptiness branch) with no `reason=`, and a `@metric` that falls back to `0`/`0.0` when its denominator is empty (`if not values: return 0.0`, `x / n if n else 0.0`, `len(x) or 1`). Spread metrics are exempt. Warning severity ([#73](https://github.com/Generality-Labs/inspect-evals-lint/issues/73)).
