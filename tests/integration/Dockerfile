FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 nftables iproute2 curl procps && rm -rf /var/lib/apt/lists/*
