FROM python:3.11.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY proxy.py governance.py .
CMD ["uvicorn", "proxy:app", "--host", "0.0.0.0", "--port", "8001"]
