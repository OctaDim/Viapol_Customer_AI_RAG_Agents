FROM golang:1.24.8-bookworm AS build
ENV CGO_ENABLED=0
# The upstream Community release is distributed as source.
ARG MINIO_RELEASE=RELEASE.2025-10-15T17-29-55Z
ARG MC_RELEASE=RELEASE.2025-08-13T08-35-41Z
RUN git clone --depth 1 --branch "$MINIO_RELEASE" https://github.com/minio/minio.git /src/minio && \
    cd /src/minio && go build -p 4 -trimpath -ldflags="-s -w" -o /out/minio .
RUN git clone --depth 1 --branch "$MC_RELEASE" https://github.com/minio/mc.git /src/mc && \
    cd /src/mc && go build -p 4 -trimpath -ldflags="-s -w" -o /out/mc .

FROM debian:bookworm-slim
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /out/minio /out/mc /usr/local/bin/
COPY scripts/provision.sh /usr/local/bin/viapol-provision
ENTRYPOINT ["minio"]
