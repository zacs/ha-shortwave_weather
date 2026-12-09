# syntax=docker/dockerfile:1
#
# Marine WEFAX + NAVTEX receiver for the Airspy HF+ Discovery. amd64 only.
#
#   docker build -t marinewx .                 # the app (last stage)
#   docker build --target test -t marinewx-test . && docker run --rm marinewx-test
#
# Stages: airspyhf (build libairspyhf and its tools), base (Python app on
# Debian packages), test (base + pytest + tests), runtime (the default).

# ---------------------------------------------------------------- libairspyhf
FROM debian:trixie-slim AS airspyhf

# Pinned by commit, not by tag: the newest tag (1.6.8, 2020) lacks two fixes
# in code that runs on every open and close, i.e. on every retune:
#   0130450  use-after-free in free_transfers() (airspyhf_close)
#   057f287  heap overflow reading sample-rate architectures (airspyhf_open)
# The SHA pins the exact source. Debian trixie ships 1.6.8, so it is not used.
# See docs/DESIGN.md, "libairspyhf version".
ARG AIRSPYHF_REPO=https://github.com/airspy/airspyhf.git
ARG AIRSPYHF_COMMIT=eebf116c4a1dc52a6978a3a1f7968a5fa7f065f9

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential cmake pkg-config libusb-1.0-0-dev git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git init -q airspyhf \
 && cd airspyhf \
 && git remote add origin "$AIRSPYHF_REPO" \
 && git fetch -q --depth 1 origin "$AIRSPYHF_COMMIT" \
 && git checkout -q FETCH_HEAD \
 && test "$(git rev-parse HEAD)" = "$AIRSPYHF_COMMIT"

RUN cmake -S airspyhf -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr/local -DINSTALL_UDEV_RULES=OFF \
 && cmake --build build -j"$(nproc)" \
 && DESTDIR=/out cmake --install build \
 && rm -rf /out/usr/local/include /out/usr/local/lib/*.a /out/usr/local/lib/pkgconfig

# ---------------------------------------------------------------- app
FROM debian:trixie-slim AS base

# Python and its libraries from Debian: security fixes arrive with a rebuild,
# no pip, no compiler in the image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-numpy python3-scipy python3-aiohttp python3-jinja2 python3-pil \
      libusb-1.0-0 tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY --from=airspyhf /out/usr/local/ /usr/local/
RUN ldconfig \
 && ! ldd /usr/local/bin/airspyhf_rx | grep -q "not found" \
 && airspyhf_lib_version

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data \
    WEB_PORT=8080

WORKDIR /app
COPY marinewx /app/marinewx
RUN python3 -c "import marinewx.supervisor, marinewx.web.app, marinewx.ha.rest, marinewx.postprocess"

# ---------------------------------------------------------------- tests
FROM base AS test
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pytest \
 && rm -rf /var/lib/apt/lists/*
COPY pytest.ini /app/
COPY tests /app/tests
COPY tools /app/tools
COPY compose.yaml .env.example Dockerfile /app/
CMD ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]

# ---------------------------------------------------------------- runtime (default)
FROM base AS runtime
LABEL org.opencontainers.image.title="Shortwave Weather" \
      org.opencontainers.image.description="WEFAX and NAVTEX receiver for the Airspy HF+ Discovery, with a web UI and Home Assistant publishing"
# Runs as root: libusb must open /dev/bus/usb/BBB/DDD read-write, and the
# host's device nodes are root-owned unless a udev rule says otherwise. See the
# README ("Running as a non-root user") for the alternative.
VOLUME /data
EXPOSE 8080
# Healthy = the web server answers and the supervisor heartbeat is fresh. No
# SDR or no signal is not unhealthy: restarting would not fix propagation.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
  CMD ["python3", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('WEB_PORT', '8080'), timeout=8)"]
STOPSIGNAL SIGTERM
CMD ["python3", "-m", "marinewx"]
