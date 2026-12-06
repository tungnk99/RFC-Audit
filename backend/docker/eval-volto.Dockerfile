# Real-world MASQUE (RFC 9298 CONNECT-UDP + RFC 9297) SUT: vcarus/volto v1.8.11 (Rust)
# Reuses cached debian:bookworm-slim + aioquic runtime layer + static musl binary.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip openssl \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages aioquic \
 && mkdir -p /sut \
 && openssl req -x509 -newkey rsa:2048 -keyout /sut/key.pem -out /sut/cert.pem \
    -days 365 -nodes -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
COPY volto.tar.gz /tmp/volto.tar.gz
RUN tar -xzf /tmp/volto.tar.gz -C /sut && rm -f /tmp/volto.tar.gz \
 && find /sut -maxdepth 2 -type f -name volto -exec mv {} /sut/volto \; \
 && printf '400ec9c752b45a5686d917895432ad41d374bfcf\n' > /sut/.rev
RUN cat <<'EOF' > /sut/volto.toml
[server]
listen = "127.0.0.1:4433"
cert = "/sut/cert.pem"
key = "/sut/key.pem"

[auth]
users = []

[security]
allow_private_networks = true
EOF
RUN chmod 755 /sut/volto && chmod 644 /sut/cert.pem /sut/key.pem /sut/.rev /sut/volto.toml
USER nobody
