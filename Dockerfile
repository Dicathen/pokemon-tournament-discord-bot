FROM python:3.13-slim

LABEL org.opencontainers.image.title="Pokemon Tournament Discord Bot"
LABEL org.opencontainers.image.source="https://github.com/CheesiePants/pokemon-tournament-discord-bot"

# TOURNAMENT_DATABASE_PATH selects the tournament bot (bot.py falls back to the
# legacy bot only when DATABASE_PATH is set and this is not). Team logos are
# stored next to the database, so both live on the persistent /data volume.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TOURNAMENT_DATABASE_PATH=/data/tournament.db \
    TOURNAMENT_TIMEZONE=America/Chicago

WORKDIR /app

COPY requirements.txt ./

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# Runs as root so it can write to root-owned volumes/bind mounts. To run
# unprivileged (e.g. Unraid), pass --user 99:100 and give /data that owner.
RUN mkdir -p /data

VOLUME ["/data"]

# On first start, seed the volume with the bundled OffSeason 7.5 snapshot
# (the engine only auto-seeds its default /app/tournament.db path).
CMD ["sh", "-c", "if [ ! -e \"$TOURNAMENT_DATABASE_PATH\" ] && [ -f /app/data/offseason_7_5_test.sqlite3 ]; then mkdir -p \"$(dirname \"$TOURNAMENT_DATABASE_PATH\")\" && cp /app/data/offseason_7_5_test.sqlite3 \"$TOURNAMENT_DATABASE_PATH\"; fi; exec python bot.py"]
