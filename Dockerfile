# cmcut用イメージ(Comskip + ffmpeg + python3)。
# cmcut.nix の cmcut-build-image.service が podman build でビルドする。
# WebUI・パイプライン本体(app/)とcomskip.iniはイメージに含めず、実行時にマウントする。

# --- builder: Comskipをソースからビルドする ---
FROM debian:latest AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        autoconf \
        automake \
        build-essential \
        ca-certificates \
        git \
        libargtable2-dev \
        libavcodec-dev \
        libavformat-dev \
        libavutil-dev \
        libswscale-dev \
        libtool \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/erikkaashoek/Comskip /usr/src/comskip \
    && cd /usr/src/comskip \
    && ./autogen.sh \
    && ./configure \
    && make -j"$(nproc)"

# --- runtime: 実行に必要なものだけを入れる ---
FROM debian:latest

# comskipが使うlibav系の共有ライブラリはffmpegパッケージの依存として入る。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libargtable2-0 \
        python3 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /usr/src/comskip/comskip /usr/local/bin/comskip

# 共有ライブラリの不足を、実行時ではなくビルド時に検出する。
RUN ! ldd /usr/local/bin/comskip | grep "not found"

# 日本語ファイル名・ログをUTF-8で扱う。
ENV LANG=C.UTF-8

EXPOSE 8890
