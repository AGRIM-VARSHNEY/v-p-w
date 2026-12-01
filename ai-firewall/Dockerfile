FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd --create-home aifw && mkdir -p /data && chown aifw /data
USER aifw

ENV AIFW_CONFIG=/config/aifw.yaml
EXPOSE 8080
CMD ["aifw", "serve", "--host", "0.0.0.0", "--port", "8080"]
