FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv/app

COPY requirements.txt /srv/app/requirements.txt
RUN pip install --no-cache-dir -r /srv/app/requirements.txt

COPY app/ /srv/app/
COPY samples/ /srv/samples/

ENV DB_PATH=/data/quotes.db \
    SAMPLES_DIR=/srv/samples \
    PORT=8000

VOLUME ["/data"]
EXPOSE 8000

CMD ["python", "server.py"]
