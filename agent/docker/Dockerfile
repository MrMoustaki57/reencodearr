FROM python:3.12-slim-bookworm
# intel-media-va-driver + libmfx-gen1.2 : GPU Intel (Quick Sync) ; mesa-va-drivers : GPU AMD (VAAPI),
# si /dev/dri est passe au conteneur
RUN apt-get update && apt-get install -y --no-install-recommends curl xz-utils ca-certificates \
        intel-media-va-driver libmfx-gen1.2 mesa-va-drivers \
    && rm -rf /var/lib/apt/lists/*
# ffmpeg avec NVENC : il charge libnvidia-encode fournie par le runtime NVIDIA du Docker hote.
#   FFMPEG=btbn (defaut) : ffmpeg 8.x statique de BtbN, pilote NVIDIA 570 ou plus sur l'hote
#   FFMPEG=jellyfin      : jellyfin-ffmpeg 7 (depot apt Jellyfin), pour un pilote plus ancien (550 de Debian 13...)
#                          et les GPU Pascal ; publiee avec le suffixe -ffmpeg7
ARG FFMPEG=btbn
ARG FFMPEG_URL=https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz
RUN set -e; if [ "$FFMPEG" = jellyfin ]; then \
        apt-get update && apt-get install -y --no-install-recommends gnupg \
        && mkdir -p /etc/apt/keyrings \
        && curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key | gpg --dearmor -o /etc/apt/keyrings/jellyfin.gpg \
        && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/jellyfin.gpg] https://repo.jellyfin.org/debian bookworm main" \
            > /etc/apt/sources.list.d/jellyfin.list \
        && apt-get update && apt-get install -y --no-install-recommends jellyfin-ffmpeg7 \
        && apt-get purge -y gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
        && ln -s /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/local/bin/ffmpeg \
        && ln -s /usr/lib/jellyfin-ffmpeg/ffprobe /usr/local/bin/ffprobe; \
    else \
        curl -fsSL "$FFMPEG_URL" -o /tmp/ff.tar.xz \
        && tar -xJf /tmp/ff.tar.xz -C /usr/local/bin --strip-components=2 --wildcards '*/bin/ffmpeg' '*/bin/ffprobe' \
        && rm /tmp/ff.tar.xz; \
    fi; \
    ffmpeg -hide_banner -encoders | grep -q hevc_nvenc
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENV NVIDIA_DRIVER_CAPABILITIES=compute,video,utility PYTHONUNBUFFERED=1
VOLUME /data
ENTRYPOINT ["/entrypoint.sh"]
