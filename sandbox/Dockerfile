FROM python:3.11.11-slim
RUN pip install --no-cache-dir fastapi==0.115.6 uvicorn==0.34.0 pydantic==2.10.4 pytest==8.3.4
WORKDIR /app
COPY runner.py .
CMD ["uvicorn", "runner:app", "--host", "0.0.0.0", "--port", "8002"]
