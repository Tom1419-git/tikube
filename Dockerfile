FROM rclone/rclone:1.76.1 AS rclone

FROM python:3.13-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends bash ca-certificates fontconfig tini zstd \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 1000 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin mcadmin \
 && install -d -o mcadmin -g mcadmin -m 0700 /data
COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
COPY app /app
RUN python -m compileall -q /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp \
    MCADMIN_DATA=/data MCADMIN_BIND=0.0.0.0 MCADMIN_PORT=8080 MCADMIN_STOP_ON_EXIT=1 \
    RCLONE_CONFIG=/data/rclone/rclone.conf
USER mcadmin
WORKDIR /data
VOLUME /data
EXPOSE 8080 25565
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8080/healthz', timeout=4)"]
ENTRYPOINT ["tini", "--", "python", "/app/app.py"]
CMD ["serve"]
