---
description: Run the commit gate — ruff check and the full suite — and report honestly
---

Run this repository's gate and report the result without softening it.

```bash
make check
```

That is `ruff check .`, `ruff format --check .`, then the full suite (281 tests,
~120 s). It needs Postgres on 5433 and Redis on 6380; `make up` starts them.

If the format check is what failed, run `make format` and commit the reflow on
its own — never folded into a behaviour change.

When reporting:

- **If it passes**, say so plainly with the test count. Do not add caveats you
  did not measure.
- **If it fails**, paste the failing output. Never summarise a failure as
  "mostly passing" or report an unfinished run as done.
- **If the stack is down**, say that instead of reporting a pass — the pre-commit
  hook refuses to run rather than skipping for exactly this reason, and so should
  you.
