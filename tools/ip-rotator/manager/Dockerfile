FROM python:3.14-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app/manager/
COPY config.yaml /app/config.yaml

ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "manager"]
