FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TEMP_DIR=/app/tmp
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-writer libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home indexer
COPY pyproject.toml requirements.lock ./
COPY ivp_indexer ./ivp_indexer
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps . \
    && mkdir /app/tmp && chown -R indexer:indexer /app
USER indexer
EXPOSE 8000
CMD ["uvicorn", "ivp_indexer.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
