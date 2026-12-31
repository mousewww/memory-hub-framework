FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY . /app

RUN useradd --create-home --uid 10001 memoryhub \
    && mkdir -p /app/data \
    && chown -R memoryhub:memoryhub /app

USER memoryhub

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import socket; s=socket.create_connection(('127.0.0.1', 8765), 2); s.close()"

CMD ["python", "mh.py", "serve"]
