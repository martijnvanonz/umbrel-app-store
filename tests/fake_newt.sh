#!/bin/bash
# Fake `newt` for tests/newt.sh. Behaviour comes from $FAKE_CTL/mode:
#   ok    -> log lines (one contains the secret), write the health file, run until TERM
#   exit  -> log a line and exit with code 3 at once
#   hang  -> run until TERM but never become healthy
if [ "${1:-}" = "version" ]; then printf "  A banner line 1.0 that is not the version\n\n9.9.9\n"; exit 0; fi
FAKE_CTL="$(dirname "$HEALTH_FILE")/ctl"   # newt only gets a minimal environment
echo x >> "$FAKE_CTL/starts"
echo $$ > "$FAKE_CTL/pid"
echo "$PANGOLIN_ENDPOINT $NEWT_ID ${#NEWT_SECRET} args=$# $* config=${CONFIG_FILE:-}" > "$FAKE_CTL/env"
echo "$NEWT_SECRET" > "$FAKE_CTL/secret"
echo "INFO: starting, authenticating with secret $NEWT_SECRET"
trap 'echo term >> "$FAKE_CTL/events"; rm -f "$HEALTH_FILE"; exit 0' TERM
case "$(cat "$FAKE_CTL/mode")" in
  ok)   sleep 0.3; echo ok > "$HEALTH_FILE"; echo "INFO: Tunnel connection to server established successfully!"
        while :; do sleep 0.1; done ;;
  exit) echo "ERROR: fake failure"; exit 3 ;;
  *)    while :; do sleep 0.1; done ;;
esac
