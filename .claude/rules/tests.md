---
paths:
  - "tests/**/*.py"
---

# Tests

- One test for each behaviour, and no two tests for the same one.
- The lists of exact names, such as the tools Claude gets, are exact on purpose. When one fails, decide whether the new item belongs there before you add it.
- Tests never call the real API or Stripe: use `fake_api`, `fakes.py` and `fake_stripe.py`.