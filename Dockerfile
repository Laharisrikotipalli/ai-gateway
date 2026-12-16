# Image for the Python services: mock providers (A, B) and the tenant token ledger.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ /app/src/
COPY inputs/ /app/inputs/
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1
USER nobody
EXPOSE 8080 8000
CMD ["uvicorn", "mock_provider.app:app", "--host", "0.0.0.0", "--port", "8080"]
