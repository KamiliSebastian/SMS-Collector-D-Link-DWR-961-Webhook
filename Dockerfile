FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY collector.py ./

# Wolumen na historię i zbiór widzianych tagów
VOLUME ["/data"]

CMD ["python", "-u", "collector.py"]