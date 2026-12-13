# Newt binary: copied from the official image (static Go binary, CGO_ENABLED=0),
# pinned by multi-arch index digest. fosrl/newt 1.22.2 at pin time.
FROM fosrl/newt:1.22.2@sha256:811c1b8c383f344b60e9a264bcc4b087496de9b4a56637e7fc78e3b43c587f34 AS newt

# Base image pinned by multi-arch index digest (alpine 3.20.10 at pin time).
FROM alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
RUN apk add --no-cache python3 ca-certificates tzdata
COPY --from=newt /usr/local/bin/newt /usr/local/bin/newt
COPY server.py /app/server.py
RUN chmod 0755 /app/server.py /usr/local/bin/newt
# server.py starts as root only to fix ownership of /state, then drops to uid 10001.
ENTRYPOINT ["python3", "-u", "/app/server.py"]
