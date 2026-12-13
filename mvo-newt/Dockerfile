# Pangolin CLI binary (Newt is built into it: `pangolin-cli up site`). Copied from the
# official image (static Go binary, CGO_ENABLED=0), pinned by multi-arch index digest.
# fosrl/pangolin-cli 0.24.3 at pin time. Newt itself is being phased out in favour of this CLI.
FROM fosrl/pangolin-cli:0.24.3@sha256:6d3d7e3ad591c600f2542a48ca4b342efc89ea17aa10fdca8c594c6d80100beb AS cli

# Base image pinned by multi-arch index digest (alpine 3.20.10 at pin time).
FROM alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
RUN apk add --no-cache python3 ca-certificates tzdata
COPY --from=cli /usr/local/bin/pangolin-cli /usr/local/bin/pangolin-cli
COPY server.py /app/server.py
RUN chmod 0755 /app/server.py /usr/local/bin/pangolin-cli
# server.py starts as root only to fix ownership of /state, then drops to uid 10001.
ENTRYPOINT ["python3", "-u", "/app/server.py"]
