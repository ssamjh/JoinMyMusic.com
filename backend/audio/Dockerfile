# go-librespot is built from a fork (it adds the hold_at_end player setting) in a Debian
# build stage, so the binary links against the same libraries as the runtime image below.
FROM golang:1.25-bookworm AS go-librespot

# A branch or a full commit SHA. The clone below works for either.
ARG GO_LIBRESPOT_REPO=https://github.com/ssamjh/go-librespot.git
ARG GO_LIBRESPOT_REF=hold-at-end

RUN apt-get update && apt-get install -y --no-install-recommends \
        git ca-certificates pkg-config libasound2-dev libogg-dev libvorbis-dev libflac-dev libmpg123-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git init \
    && git remote add origin "${GO_LIBRESPOT_REPO}" \
    && git fetch --depth 1 origin "${GO_LIBRESPOT_REF}" \
    && git checkout FETCH_HEAD

RUN mkdir -p /out \
    && CGO_ENABLED=1 go build -trimpath -o /out/go-librespot ./cmd/daemon

# FFmpeg is built from source in a Debian build stage, so the binary links against the same
# libraries as the runtime image below. It is a static build (no libav* shared libraries), so it
# cannot interfere with the libav* libraries that Liquidsoap uses from the Debian packages.
FROM debian:bookworm-slim AS ffmpeg

ARG FFMPEG_VERSION=9.1
ARG FFMPEG_SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential nasm pkg-config xz-utils libzmq3-dev libgnutls28-dev \
    && rm -rf /var/lib/apt/lists/*

ADD https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz /tmp/ffmpeg.tar.xz

# Audio only: azmq (live control), TLS for rtmps/https (gnutls), and the default native
# codecs, muxers, protocols and filters. Everything else that could be auto-detected is off.
RUN echo "${FFMPEG_SHA256}  /tmp/ffmpeg.tar.xz" | sha256sum -c - \
    && mkdir /tmp/ffmpeg-src && tar -xJf /tmp/ffmpeg.tar.xz -C /tmp/ffmpeg-src --strip-components=1 \
    && cd /tmp/ffmpeg-src \
    && ./configure --prefix=/opt/ffmpeg --disable-autodetect --enable-libzmq --enable-gnutls \
        --disable-doc --disable-debug --disable-ffplay --disable-ffprobe \
    && make -j"$(nproc)" \
    && make install

FROM debian:bookworm-slim

ARG VBAN_VERSION=v2.2.0
ARG VBAN_EMITTER_SHA256=48f8ef69f4d0521450d1937116f5fb4f0e9f672964b34ac1d01bc00329998dd0
ARG VBAN_RECEPTOR_SHA256=efb0ad75bac5e50cb96482dbc41971ce2c361edb6c81acdf5dec34bb7cbf44ce

# VBAN's upstream release binaries are Linux amd64 only.
RUN if [ "$(dpkg --print-architecture)" != amd64 ]; then \
        echo "This image requires Linux amd64 for the prebuilt VBAN emitter." >&2; exit 1; fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates python3 python3-yaml python3-zmq liquidsoap=2.1.3-2 \
        libasound2 libpulse0 libjack-jackd2-0 libstdc++6 \
        libogg0 libvorbis0a libvorbisfile3 libflac12 libmpg123-0 libzmq5 libgnutls30 \
    && rm -rf /var/lib/apt/lists/*

ADD https://github.com/quiniouben/vban/releases/download/${VBAN_VERSION}/vban_emitter /usr/bin/vban_emitter
ADD https://github.com/quiniouben/vban/releases/download/${VBAN_VERSION}/vban_receptor /usr/bin/vban_receptor
ADD https://raw.githubusercontent.com/quiniouben/vban/${VBAN_VERSION}/COPYING /usr/share/doc/vban/COPYING

COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=go-librespot /out/go-librespot /usr/bin/go-librespot
COPY --from=go-librespot /src/LICENSE /usr/share/doc/go-librespot/LICENSE

RUN echo "${VBAN_EMITTER_SHA256}  /usr/bin/vban_emitter" | sha256sum -c - \
    && echo "${VBAN_RECEPTOR_SHA256}  /usr/bin/vban_receptor" | sha256sum -c - \
    && chmod 0755 /usr/bin/go-librespot /usr/bin/vban_emitter /usr/bin/vban_receptor \
    && chmod 0644 /usr/share/doc/go-librespot/LICENSE /usr/share/doc/vban/COPYING \
    && groupadd --system spotify \
    && useradd --system --gid spotify --home-dir /var/lib/go-librespot --no-create-home spotify \
    && mkdir -p /run/audio /var/lib/go-librespot \
    && chown spotify:spotify /run/audio /var/lib/go-librespot

COPY scripts/ /app/scripts/
COPY config/ /etc/jmm/

USER spotify
VOLUME ["/var/lib/go-librespot"]
EXPOSE 3678 8090
CMD ["python3", "/app/scripts/run.py"]
