# Real-world MASQUE (RFC 9298 CONNECT-UDP) SUT: quic-go/masque-go (Go)
# Uses host-cross-compiled Linux binary + cached debian:bookworm-slim + aioquic runtime layer.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip openssl \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages aioquic \
 && mkdir -p /sut \
 && openssl req -x509 -newkey rsa:2048 -keyout /sut/key.pem -out /sut/cert.pem \
    -days 365 -nodes -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
COPY masque-proxy /sut/masque-proxy
COPY masque-go.rev /sut/.rev
RUN chmod 755 /sut/masque-proxy && chmod 644 /sut/cert.pem /sut/key.pem /sut/.rev
USER nobody
