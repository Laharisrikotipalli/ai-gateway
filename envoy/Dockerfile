# Pinned Envoy data plane. curl is added only for the compose healthcheck.
FROM envoyproxy/envoy:v1.31.2
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY render-and-run.sh /usr/local/bin/render-and-run.sh
RUN chmod +x /usr/local/bin/render-and-run.sh
ENTRYPOINT ["/bin/sh", "/usr/local/bin/render-and-run.sh"]
