# Build:  docker build -f infra/hotpath.Dockerfile -t apex-hotpath .   (from apex/)
FROM rust:1.89-bookworm AS build
WORKDIR /src
COPY rust rust
COPY configs configs
RUN cargo build --release --manifest-path rust/Cargo.toml -p apex-hotpath

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 apex
COPY --from=build /src/rust/target/release/apex-hotpath /usr/local/bin/apex-hotpath
COPY configs /etc/apex
USER apex
ENV APEX_CONFIG=/etc/apex/apex.toml APEX_METRICS_LISTEN=0.0.0.0:9464
EXPOSE 9464
ENTRYPOINT ["apex-hotpath"]
CMD ["run"]
