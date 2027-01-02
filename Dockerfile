# NemoGate in a container: the guard, the offline audit of saved runs, and the package with the
# `nebius` and `proof` extras. Build from the repo root:
#   docker build -t nemogate .
#   docker run --rm --network none nemogate                    # re-scores examples/ offline
#   docker run --rm --network none -w /app/examples/quickstart nemogate python app.py
# The root .dockerignore allow-lists the build context, so .env and runs/ never enter it.
# The forked-run proof is not run from here: its Docker sandbox needs the host's daemon, and
# handing a container that socket gives it root on the host.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base

FROM ghcr.io/astral-sh/uv:0.11.17@sha256:03bdc89bb9798628846e60c3a9ad19006c8c3c724ccd2985a33145c039a0577b AS uv

# A source checkout, not a wheel: config.yaml and the proof paths are found relative to src/.
FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_NO_CACHE=1
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --extra nebius --extra proof --no-install-project
COPY src/ src/
RUN uv sync --locked --no-dev --extra nebius --extra proof

FROM base
RUN useradd --system --create-home --uid 10001 nemogate
WORKDIR /app
# Owned by root, so the running user can read the code but not change it.
COPY --from=build /app /app
COPY config.yaml nemogate.yaml ./
COPY examples/ examples/
ENV PATH=/app/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1
USER 10001
CMD ["python", "-m", "nemogate.proof.audit", "examples"]
