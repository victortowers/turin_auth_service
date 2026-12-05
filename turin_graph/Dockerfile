FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync

COPY . .
ENV PATH="/app/.venv/bin:$PATH"

CMD ["uv", "run", "uvicorn", "b4:app", "--host", "0.0.0.0", "--port", "8080", "--forwarded-allow-ips", "*"]
