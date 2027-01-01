FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .
COPY scripts ./scripts
COPY sample_data ./sample_data
ENV DATA_ROOT=/app/sample_data AUDIT_LOG=/app/logs/audit.jsonl
EXPOSE 8000
CMD ["safe-private-data-mcp", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
