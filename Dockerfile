FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Paris

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY database.py open_prices_client.py vision_parser.py google_tasks_client.py meal_planner.py bot.py ./

RUN mkdir -p /app/data && chown -R appuser:appuser /app/data

USER appuser

CMD ["python", "bot.py"]
