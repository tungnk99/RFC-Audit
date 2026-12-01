# Real-world MASQUE (RFC 9298 CONNECT-UDP + RFC 9297 Capsule) SUT: Kotodian/masque-rs (Rust + Cloudflare quiche)
# Uses locally cached debian:bookworm-slim to avoid slow Docker Hub pulls.
FROM debian:bookworm-slim AS build
ARG REV=main
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl cmake pkg-config clang build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
ENV PATH="/root/.cargo/bin:${PATH}"
RUN git clone --depth 1 --branch "${REV}" --quiet https://github.com/Kotodian/masque-rs.git /src/masque-rs \
 && git -C /src/masque-rs rev-parse HEAD > /src/REV
WORKDIR /src/masque-rs
RUN cargo build --release --bin masque-server

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip openssl \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages aioquic \
 && mkdir -p /sut \
 && openssl req -x509 -newkey rsa:2048 -keyout /sut/key.pem -out /sut/cert.pem \
    -days 365 -nodes -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
COPY --from=build /src/masque-rs/target/release/masque-server /sut/masque-server
COPY --from=build /src/REV /sut/.rev
RUN cat <<'EOF' > /sut/masque.toml
[server]
listen_addr = "127.0.0.1:4433"

[tls]
cert_path = "/sut/cert.pem"
key_path = "/sut/key.pem"

[udp_proxy]
enabled = true
uri_template = "/.well-known/masque/udp/{target_host}/{target_port}/"
allow_targets = ["127.0.0.1/32"]
deny_targets = []

[ip_proxy]
enabled = false
EOF
RUN chmod 755 /sut/masque-server && chmod 644 /sut/cert.pem /sut/key.pem /sut/.rev /sut/masque.toml
USER nobody
