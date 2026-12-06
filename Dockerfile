FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata && rm -rf /var/lib/apt/lists/*
# controle de qualite VMAF : le ffmpeg de Debian n'a pas libvmaf, on ajoute un ffmpeg statique a part (version figee)
COPY --from=mwader/static-ffmpeg:7.1.1@sha256:11a44711684c0b9f754c047dcd64235b8b52deab251bd0e0a86f22faa160749c \
     /ffmpeg /usr/local/bin/ffmpeg-vmaf
RUN /usr/local/bin/ffmpeg-vmaf -hide_banner -filters | grep -q ' libvmaf '
WORKDIR /srv
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.txt -c requirements.lock
COPY app ./app
COPY agent ./agent
# heure locale : bilan du dimanche soir, heures creuses, heures des alertes (modifiable par TZ dans le compose)
ENV SERIES_DIR=/series MOVIES_DIR=/movies DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Europe/Paris
EXPOSE 8095
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/api/setup', timeout=4)"]
# un seul processus : la file d'attente et les scans vivent en memoire du serveur
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8095", "--workers", "1"]
