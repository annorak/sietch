FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.31 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM build AS exit-tests
RUN uv sync --locked --no-editable --no-cache
COPY tests/chaos ./tests/chaos
COPY alembic.ini ./
ENV PYTHONPATH=/app/src:/app/tests PYTHONUNBUFFERED=1
ENTRYPOINT ["/app/.venv/bin/python", "-m", "pytest", "-s", "-p", "no:cacheprovider"]
CMD ["tests/chaos"]

FROM python:3.12-slim AS runtime
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY config ./config
ENV PATH="/app/.venv/bin:${PATH}" PYTHONUNBUFFERED=1
USER 65532:65532
ENTRYPOINT ["permits"]
CMD ["--help"]


FROM runtime AS browser-worker
USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN playwright install --with-deps --only-shell chromium && chmod -R a+rX /opt/playwright
USER 65532:65532

FROM runtime AS worker
