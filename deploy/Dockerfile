FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# Dependencies first, against an empty package, so that editing Agnes's code
# doesn't re-download them on every deploy.
COPY pyproject.toml ./
RUN mkdir -p src/agnes && touch src/agnes/__init__.py \
    && pip install ".[server]" && pip uninstall -y agnes

COPY src ./src
ENV PYTHONPATH=/app/src

CMD ["python", "-m", "agnes.server"]
