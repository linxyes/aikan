FROM python:3.11-slim
WORKDIR /app
COPY providers.py feed_server.py snapshot_job.py index.html ./
ENV PYTHONUNBUFFERED=1 PORT=8899 INTERVAL=3.0
EXPOSE 8899
CMD ["python", "feed_server.py"]
