FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY fuel_drain_guard ./fuel_drain_guard

RUN pip install --no-cache-dir .

EXPOSE 8787
VOLUME ["/data"]

ENTRYPOINT ["fuel-drain-guard-server"]
CMD ["--host", "0.0.0.0", "--port", "8787", "--db", "/data/fuel_drain_guard.db"]
