# The official OpenClaw image plus the gpu-butler plugin (tools + skill).
# The plugin is copied in rather than bind-mounted: OpenClaw refuses to load
# plugins from world-writable paths, and Windows bind mounts look that way.
ARG OPENCLAW_IMAGE_TAG=2026.12.16
FROM ghcr.io/openclaw/openclaw:${OPENCLAW_IMAGE_TAG}

USER root
COPY plugin /opt/gpu-butler-plugin
RUN chown -R root:root /opt/gpu-butler-plugin && chmod -R u=rwX,go=rX /opt/gpu-butler-plugin
USER node
