FROM python:3.13-slim

WORKDIR /app
COPY pyproject.toml ./
COPY src/ src/
RUN pip install --no-cache-dir .

CMD ["cartiq", "mcp", "--host", "0.0.0.0"]
