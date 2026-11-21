FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home newsroom
COPY *.py ./
RUN mkdir /data && chown newsroom:newsroom /data
USER newsroom
ENV PYTHONUNBUFFERED=1 COORDINATOR_DATA_DIR=/data
CMD ["python", "coordinator_server.py", "--bind", "0.0.0.0", "--port", "8787"]
