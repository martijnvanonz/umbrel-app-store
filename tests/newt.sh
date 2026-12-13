#!/bin/bash
# Tests for mvo-newt/server.py against a fake `newt` binary (tests/fake_newt.sh).
# Run on its own or via tests/run.sh. Needs bash, python3, curl.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/../mvo-newt"
TMP="$(mktemp -d)"
trap 'kill $(jobs -p) 2>/dev/null; wait 2>/dev/null; rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
ok(){ PASS=$((PASS+1)); echo "  PASS  $1"; }
bad(){ FAIL=$((FAIL+1)); echo "  FAIL  $1"; }
check(){ if eval "$1"; then ok "$2"; else bad "$2"; fi; }

free_port(){ python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])'; }
SECRET="s3cr3t-VALUE-0123456789"
SECRET2="another-SECRET-9876543210"
EP="https://pangolin.example.com"

# --- server lifecycle -------------------------------------------------------
new_server(){
  stop_server
  S="$TMP/state"; C="$TMP/health/ctl"; rm -rf "$S" "$TMP/health"; mkdir -p "$S" "$C"
  echo "${1:-ok}" > "$C/mode"
  PORT="$(free_port)"
  URL="http://127.0.0.1:$PORT"
  STATE_DIR="$S" PORT="$PORT" NEWT_BIN="$HERE/fake_newt.sh" HEALTH_FILE="$TMP/health/health" \
    BACKOFF_MIN=0.3 BACKOFF_MAX=0.6 STABLE_AFTER=100 TICK=0.1 \
    python3 -I "$APP/server.py" > "$TMP/server.out" 2>&1 &
  SPID=$!
  for _ in $(seq 50); do (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null && break; sleep 0.1; done
}
stop_server(){
  [ -n "${SPID:-}" ] && kill "$SPID" 2>/dev/null && wait "$SPID" 2>/dev/null
  SPID=""
  [ -f "${C:-/nonexistent}/pid" ] && kill "$(cat "$C/pid")" 2>/dev/null
  true
}
token(){ curl -s "$URL/" | sed -n 's/.*name="_csrf" value="\([0-9a-f]*\)".*/\1/p' | head -1; }
# post_save ENDPOINT ID SECRET -> prints the HTTP code, body in $TMP/body.html
post_save(){
  curl -s -o "$TMP/body.html" -w '%{http_code}' -X POST --data-urlencode "_csrf=$(token)" \
    --data-urlencode "endpoint=$1" --data-urlencode "id=$2" --data-urlencode "secret=$3" "$URL/save"
}
post_toggle(){ curl -s -o /dev/null -w '%{http_code}' -X POST -d "_csrf=$(token)&action=$1" "$URL/toggle"; }
jget(){ curl -s "$URL/api/status" | python3 -c "import sys,json;print(json.load(sys.stdin)$1)"; }
wait_for(){ # wait_for SECONDS COMMAND
  local n=$(( $1 * 10 )); shift
  for _ in $(seq "$n"); do eval "$*" && return 0; sleep 0.1; done; return 1
}
state_is(){ [ "$(jget "['state']")" = "$1" ]; }
starts(){ [ -f "$C/starts" ] && wc -l < "$C/starts" | tr -d ' ' || echo 0; }

echo "== newt app: static checks"
python3 -m py_compile "$APP/server.py" && ok "py_compile server.py" || bad "py_compile server.py"
rm -rf "$APP/__pycache__"
bash -n "$HERE/newt.sh" && bash -n "$HERE/fake_newt.sh" && ok "bash -n test scripts" || bad "bash -n test scripts"
check "! grep -q ':latest' '$APP/docker-compose.yml' '$APP/Dockerfile'" "no :latest tag in compose or Dockerfile"
check "grep -Eq '^FROM .*@sha256:[0-9a-f]{64}' '$APP/Dockerfile'" "Dockerfile base images are pinned by digest"

echo "== newt app: not configured"
new_server ok
check "[ \"\$(curl -s -o /dev/null -w '%{http_code}' $URL/)\" = 200 ]" "GET / returns 200"
check "state_is not_configured" "state is not_configured"
check "[ \"\$(starts)\" = 0 ]" "newt is not started without settings"
wait_for 3 '[ "$(jget "[\"version\"]")" = 9.9.9 ]'
W="$(curl -s "$URL/widgets/status")"
check "echo '$W' | python3 -c 'import sys,json;d=json.load(sys.stdin);t=[i[\"title\"] for i in d[\"items\"]];assert d[\"type\"]==\"four-stats\" and t==[\"Status\",\"Uptime\",\"Reconnects\",\"Pangolin CLI\"],t;assert d[\"items\"][0][\"text\"]==\"Not configured\";assert d[\"items\"][3][\"text\"]==\"9.9.9\"'" "widget JSON: four stats, version from the binary"
check "curl -s $URL/ | grep -q 'Pangolin address'" "settings page shows the endpoint field"

echo "== newt app: CSRF and origin"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -d "_csrf=wrong&endpoint=$EP&id=abc&secret=$SECRET" "$URL/save")"
check "[ '$CODE' = 403 ]" "POST with wrong CSRF token returns 403"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -d "endpoint=$EP&id=abc&secret=$SECRET" "$URL/save")"
check "[ '$CODE' = 403 ]" "POST without CSRF token returns 403"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Origin: http://evil.example' -d "_csrf=$(token)&endpoint=$EP&id=abc&secret=$SECRET" "$URL/save")"
check "[ '$CODE' = 403 ]" "POST with a foreign Origin returns 403"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Origin: http://evil.example' -d "_csrf=$(token)&action=stop" "$URL/toggle")"
check "[ '$CODE' = 403 ]" "toggle with a foreign Origin returns 403"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -d "_csrf=wrong&action=stop" "$URL/toggle")"
check "[ '$CODE' = 403 ]" "toggle with wrong CSRF returns 403"
check "[ ! -e '$S/config.json' ]" "rejected POSTs stored nothing"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Origin: $URL" -d "_csrf=$(token)&endpoint=http://x&id=abc&secret=$SECRET" "$URL/save")"
check "[ '$CODE' = 200 ]" "POST with a matching Origin is accepted (here: re-rendered with errors)"
CODE="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Length: 99999' -d x "$URL/save")"
check "[ '$CODE' = 413 ] || [ '$CODE' = 000 ]" "oversized body is refused"

echo "== newt app: validation"
for case in "http://pangolin.example.com|abc|$SECRET|endpoint must be https" \
            "ftp://x.example.com|abc|$SECRET|endpoint must be https" \
            "https://|abc|$SECRET|endpoint without host" \
            "https://user:pw@pangolin.example.com|abc|$SECRET|endpoint with credentials" \
            "https://pangolin.example.com?x=1|abc|$SECRET|endpoint with query" \
            "https://pangolin.exa mple.com|abc|$SECRET|endpoint with space" \
            "$EP||$SECRET|empty id" \
            "$EP|bad id!|$SECRET|id with bad characters" \
            "$EP|abc|short|too short secret" \
            "$EP|abc|has space inside1|secret with space" \
            "$EP|abc||missing secret on first save"; do
  IFS='|' read -r e i s label <<< "$case"
  CODE="$(post_save "$e" "$i" "$s")"
  check "[ '$CODE' = 200 ] && [ ! -e '$S/config.json' ] && grep -q 'class=\"err\"' '$TMP/body.html'" "rejected: $label"
done
CODE="$(post_save "http://bad" "abc" "$SECRET")"
check "! grep -q '$SECRET' '$TMP/body.html'" "secret is not echoed back on a validation error"
check "[ \"\$(starts)\" = 0 ]" "invalid saves never start newt"
printf 'not json{' > "$S/config.json"; sleep 0.2
check "[ \"\$(curl -s -o /dev/null -w '%{http_code}' $URL/)\" = 200 ]" "corrupt config.json does not crash the page"
rm -f "$S/config.json"

echo "== newt app: save, connect, secret handling"
new_server ok
CODE="$(post_save "$EP/" "site-1.A_b" "$SECRET")"
check "[ '$CODE' = 303 ]" "valid save returns 303"
check "[ \"\$(stat -f '%Lp' '$S/config.json' 2>/dev/null || stat -c '%a' '$S/config.json')\" = 600 ]" "config.json has mode 0600"
check "python3 -c 'import json;d=json.load(open(\"$S/config.json\"));assert d[\"endpoint\"]==\"$EP\" and d[\"id\"]==\"site-1.A_b\" and d[\"secret\"]==\"$SECRET\"'" "config stored (trailing slash trimmed)"
check "wait_for 5 state_is connected" "status becomes connected (health file seen)"
check "[ \"\$(cat $C/env)\" = \"$EP site-1.A_b ${#SECRET} args=2 up site config=$TMP/health/newt-config.json\" ]" "pangolin-cli up site gets endpoint/id/secret by environment, only the up site arguments"
check "[ \"\$(jget \"['uptime']\")\" != None ]" "uptime is set while connected"
check "[ \"\$(jget \"['reconnects']\")\" = 0 ]" "reconnects is 0 after the first connection"
check "curl -s $URL/widgets/status | grep -q '\"text\": \"Connected\"'" "widget shows Connected"
check "! curl -s $URL/ | grep -q '$SECRET'" "page never contains the secret"
check "! curl -s $URL/api/status | grep -q '$SECRET'" "status API never contains the secret"
check "curl -s $URL/api/status | grep -q 'redacted'" "secret is redacted in the log lines"
check "curl -s $URL/ | grep -q 'set — enter a new value to replace'" "page says the secret is set"
check "curl -s $URL/ | grep -q 'value=\"site-1.A_b\"'" "page shows the stored Newt ID"

echo "== newt app: secret keeps / replaces"
N0="$(starts)"
CODE="$(post_save "$EP" "site-1.A_b" "")"
check "[ '$CODE' = 303 ] && python3 -c 'import json;assert json.load(open(\"$S/config.json\"))[\"secret\"]==\"$SECRET\"'" "empty secret field keeps the stored secret"
check "wait_for 5 '[ \"\$(starts)\" -gt $N0 ] && state_is connected'" "save restarts newt"
check "grep -q term '$C/events'" "the old newt process got SIGTERM"
check "[ \"\$(cat $C/secret)\" = \"$SECRET\" ]" "restart used the kept secret"
CODE="$(post_save "$EP" "site-1.A_b" "$SECRET2")"
check "python3 -c 'import json;assert json.load(open(\"$S/config.json\"))[\"secret\"]==\"$SECRET2\"'" "a new secret replaces the old one"
check "wait_for 5 '[ \"\$(cat $C/secret)\" = \"$SECRET2\" ] && state_is connected'" "newt restarted with the new secret"
check "! curl -s $URL/ | grep -q -e '$SECRET2' -e '$SECRET'" "page shows neither secret"
check "wait_for 5 '[ \"\$(jget \"[\\\"reconnects\\\"]\")\" -ge 2 ]'" "reconnects counts restarts"

echo "== newt app: stop / start toggle"
CODE="$(post_toggle stop)"
check "[ '$CODE' = 303 ] && wait_for 5 'state_is stopped'" "stop: status becomes stopped"
check "wait_for 3 '! kill -0 \$(cat $C/pid) 2>/dev/null'" "stop: newt process is gone"
check "python3 -c 'import json;assert json.load(open(\"$S/config.json\"))[\"enabled\"] is False'" "stop is persisted"
N0="$(starts)"; sleep 1
check "[ \"\$(starts)\" = \"$N0\" ]" "stopped: newt is not restarted"
CODE="$(post_toggle start)"
check "wait_for 5 state_is connected" "start: status becomes connected again"

echo "== newt app: health file drives the status"
rm -f "$TMP/health/health"
check "wait_for 3 state_is connecting" "health file gone -> Connecting"
check "[ \"\$(jget \"['uptime']\")\" = None ]" "no uptime while connecting"
R0="$(jget "['reconnects']")"
echo ok > "$TMP/health/health"
check "wait_for 3 state_is connected && [ \"\$(jget \"['reconnects']\")\" = \"$((R0+1))\" ]" "health file back -> Connected, reconnects +1"

echo "== newt app: crash, backoff, recovery"
new_server exit
post_save "$EP" abc "$SECRET" >/dev/null
check "wait_for 3 state_is error" "newt exits at once -> Error"
check "jget \"['detail']\" | grep -q 'exit code 3'" "error detail names the exit code"
sleep 3.3
N="$(starts)"
# delays 0.3, 0.6, 0.6 ... (cap 0.6): about 7 starts in 3.6 s. Doubling without a cap gives 4, a fixed 0.3 s gives 12.
check "[ '$N' -ge 5 ] && [ '$N' -le 9 ]" "restarts back off exponentially and stop at the cap (starts in 3.6 s: $N)"
check "curl -s $URL/api/status | grep -q 'fake failure'" "newt's log lines are kept"
echo ok > "$C/mode"
check "wait_for 6 state_is connected" "recovers by itself once newt works"
check "[ \"\$(jget \"['reconnects']\")\" = 0 ]" "failed starts do not count as reconnects"
echo "hang" > "$C/mode"; post_save "$EP" abc "" >/dev/null
check "wait_for 4 state_is connecting" "newt running but never healthy -> Connecting"

echo "== newt app: log ring buffer"
new_server ok
post_save "$EP" abc "$SECRET" >/dev/null
for i in 1 2 3; do post_save "$EP" abc "" >/dev/null; sleep 0.2; done
check "[ \"\$(jget \"['logs'].__len__()\")\" -le 50 ]" "at most 50 log lines are kept"

echo "== newt app: clean shutdown on SIGTERM"
new_server ok
post_save "$EP" abc "$SECRET" >/dev/null
wait_for 5 state_is connected
NPID="$(cat "$C/pid")"; : > "$C/events"
kill -TERM "$SPID"
check "wait_for 10 '! kill -0 $SPID 2>/dev/null'" "server exits after SIGTERM"
wait "$SPID" 2>/dev/null; RC=$?; SPID=""
check "[ '$RC' = 0 ]" "server exit code is 0 (got $RC)"
check "grep -q term '$C/events'" "SIGTERM was forwarded to newt"
check "! kill -0 '$NPID' 2>/dev/null" "newt process is gone"
check "[ ! -e '$TMP/health/health' ]" "health file removed"

echo
echo "RESULT (newt app): $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
