# Multi-stage image: builds native Linux rman + installs valarchive via uv.
FROM debian:bookworm-slim AS rman-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake g++ git libcurl4-openssl-dev libfuse3-dev libzstd-dev ninja-build pkg-config \
    && rm -rf /var/lib/apt/lists/*

ARG RMAN_REF=master
RUN git clone --depth 1 --branch "${RMAN_REF}" --recurse-submodules https://github.com/moonshadow565/rman.git /src/rman \
    && cmake -S /src/rman -B /src/rman/build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /src/rman/build --parallel

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates fuse3 git libcurl4 libfuse3-3 libzstd1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=rman-builder /src/rman/build/rman-* /src/rman/build/rbun-* /usr/local/bin/

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv pip install --system --no-cache .

ENV VALARCHIVE_ARCHIVE_DIR=/data/valorant
ENV VALARCHIVE_INDEX_DIR=/data/index
ENV VALARCHIVE_RMAN_DIR=/usr/local/bin

ENTRYPOINT ["valarchive"]
CMD ["doctor"]
