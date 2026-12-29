# Helpdeskly

A customer support agent for an online shop. `README.md` explains how it works and why.

## Check your work

- All the tests: `uv run pytest`. They need no key and no internet.
- One file: `uv run pytest tests/test_orders.py`
- The sandbox's tests, only after changing `Dockerfile`, `compose.yaml` or `sandbox/`: `uv run pytest sandbox`. They need Docker.
- The cluster's tests, only after changing any of those, `k8s/` or `kustomization.yaml`: `uv run pytest k8s`. They need Docker, kind and kubectl.
- The evals (`python -m evals` and the `evals.*` programs) call the real API and cost money. Run them only when asked to.

## Conventions

- Everything in the repository is written in English. Helpdeskly answers in the customer's language.
- Each business rule lives in one place, such as `RETURN_WINDOW_DAYS` in `src/helpdeskly/orders.py`. Import it, never write its value again.
- Pin what the pipeline uses: Python packages in `uv.lock`, images by digest, GitHub Actions by commit SHA.
- When the behaviour changes, change `README.md` in the same pull request.