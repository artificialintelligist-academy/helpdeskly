# Helpdeskly

A customer support agent for an online shop. `README.md` explains how it works and why.

## Check your work

- All the tests: `uv run pytest`. They need no key and no internet, only the database: `docker compose up --detach --wait database`.
- One file: `uv run pytest tests/test_orders.py`
- The sandbox's tests, only after changing `Dockerfile`, `compose.yaml` or `deploy/`: `uv run pytest deploy/tests/test_sandbox.py`. They need Docker.
- The cluster's tests, only after changing any of those: `uv run pytest deploy/tests/test_cluster.py`. They need Docker, kind and kubectl.
- Who may import whom: `uv run lint-imports`.
- The evals (`python -m evals` and the `evals.*` programs) call the real API and cost money. Run them only when asked to.

## Conventions

- Everything in the repository is written in English. Helpdeskly answers in the customer's language.
- Each business rule lives in one place, such as `RETURN_WINDOW_DAYS` in `src/helpdeskly/shop/orders.py`. Import it, never write its value again.
- The tables change only with a new migration in `src/helpdeskly/db/migrations/versions/`. Never edit one that is already in `main`.
- A function that takes `db` opens its own transaction, and one that takes `conn` runs inside its caller's. Whoever keeps a limit starts with `one_at_a_time`.
- Pin what the pipeline uses: Python packages in `uv.lock`, images by digest, GitHub Actions by commit SHA.
- When the behaviour changes, change `README.md` in the same pull request.