FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[postgres]"

RUN useradd --create-home lethe && mkdir -p /data && chown lethe /data
USER lethe
WORKDIR /data

ENV LETHE_CONFIG=/config/lethe.yaml
EXPOSE 8090
CMD ["lethe", "serve", "--host", "0.0.0.0", "--port", "8090"]
