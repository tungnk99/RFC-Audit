# Independent RFC 9297 / RFC 9298 reference MASQUE server (Python aioquic)
# Reuses the exact cached debian:bookworm-slim + aioquic layer for instant builds.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip openssl \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages aioquic \
 && mkdir -p /sut \
 && openssl req -x509 -newkey rsa:2048 -keyout /sut/key.pem -out /sut/cert.pem \
    -days 365 -nodes -subj "/CN=127.0.0.1" -addext "subjectAltName=IP:127.0.0.1,DNS:localhost"
COPY ref_masque_server.py /sut/ref_masque_server.py
RUN chmod 644 /sut/ref_masque_server.py /sut/cert.pem /sut/key.pem
USER nobody
