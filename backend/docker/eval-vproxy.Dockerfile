# Real-world MASQUE (RFC 9298 CONNECT-UDP) SUT #3: 0x676e67/vproxy v2.5.5 (Rust, 427 stars)
# Reuses cached debian:bookworm-slim + aioquic runtime layer + static musl binary.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip openssl \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages aioquic \
 && mkdir -p /sut \
 && openssl req -x509 -newkey rsa:2048 -keyout /sut/key.pem -out /sut/cert.pem \
    -days 365 -nodes -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
COPY vproxy.tar.gz /tmp/vproxy.tar.gz
RUN tar -xzf /tmp/vproxy.tar.gz -C /sut && rm -f /tmp/vproxy.tar.gz \
 && find /sut -maxdepth 2 -type f -name vproxy -exec mv {} /sut/vproxy \; \
 && printf 'v2.5.5\n' > /sut/.rev
RUN chmod 755 /sut/vproxy && chmod 644 /sut/cert.pem /sut/key.pem /sut/.rev
USER nobody
