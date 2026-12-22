FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Create non-root user for security
RUN useradd --system --create-home --home-dir /app --shell /usr/sbin/nologin nhlbot

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py commands.py config.py formatting.py irc_client.py monitor.py nhl_api.py state.py teams.py ./
COPY fixtures ./fixtures

RUN mkdir -p /app/data && chown -R nhlbot:nhlbot /app

USER nhlbot

VOLUME ["/app/data"]

ENTRYPOINT ["python", "bot.py"]
