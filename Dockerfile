FROM python:3.13-slim

LABEL org.opencontainers.image.title="Pokemon Tournament Discord Bot"
LABEL org.opencontainers.image.source="https://github.com/CheesiePants/pokemon-tournament-discord-bot"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATABASE_PATH=/data/pokemon_league.db \
    TOURNAMENT_TIMEZONE=America/Chicago

WORKDIR /app

COPY requirements.txt ./

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /data \
    && chown -R nobody:nogroup /app /data

USER nobody

VOLUME ["/data"]

CMD ["python", "bot.py"]