# Gorilla Warden (spend and usage control for AI agents): proxy on 8790, dashboard on 8780.
#   docker build -t gorilla-warden .
#   docker run -d --name gorilla-warden --restart unless-stopped --stop-timeout 20 \
#     -p 127.0.0.1:8790:8790 -p 127.0.0.1:8780:8780 \
#     -v gw-data:/data -v gw-keys:/keys gorilla-warden
FROM python:3.14.4-slim
# the dashboard's "Programs on this computer" edits settings files: not from inside a container
ENV GW_CONTAINER=1
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
 && useradd --system --uid 10001 --home-dir /data gw \
 && mkdir -p /data /keys && chown gw:gw /data /keys && chmod 700 /keys
COPY gw /app/gw
# a build without personal subscription pass-through (gw/features.py), as build_bundle.py --no-subscriptions:
#   docker build --build-arg GW_NO_SUBSCRIPTIONS=1 -t gorilla-warden .
ARG GW_NO_SUBSCRIPTIONS=
RUN if [ -n "$GW_NO_SUBSCRIPTIONS" ]; then \
      printf '# written by the build (--no-subscriptions): see gw/features.py\nSUBSCRIPTIONS = False\n' \
        > /app/gw/_build_flags.py; fi
COPY LICENSE NOTICE EULA.txt /app/
COPY packaging/docker/gorilla-warden.toml /etc/gorilla-warden/gorilla-warden.toml
WORKDIR /app
USER gw
VOLUME ["/data", "/keys"]
EXPOSE 8790 8780
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=2)"]
ENTRYPOINT ["python", "-m", "gw.app", "--no-browser", "--config", "/etc/gorilla-warden/gorilla-warden.toml"]
