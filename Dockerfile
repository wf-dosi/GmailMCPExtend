FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
COPY server.py .

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
EXPOSE 3000
CMD ["python", "server.py"]
