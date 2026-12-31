#!/bin/sh
# certbot --manual-auth-hook, run inside the certbot container by renew.sh.
# Records each TXT record for a person to add; on the last challenge, waits
# until every authoritative nameserver for the zone serves all of them.
#
# Two states look alike from outside and are not (2026-12-30, when the
# records went into another zone and a run waited its full hour):
#   - the name does not exist: every nameserver answers NXDOMAIN. Waiting
#     longer cannot help once a person has had time to add the records,
#     so this fails after TLS_ABSENT_SECONDS and says the likely cause.
#   - the name exists but a nameserver does not serve this value yet.
#     That is propagation, or a value left from an earlier run, and it
#     keeps the long wait (TLS_WAIT_SECONDS).
# A lookup that fails some other way is never read as "does not exist".
# tests/test_tls_auth_hook.py runs this file against a stand-in nslookup.
set -eu

tls_dir="${TLS_DIR:-/tls}"
zone="${TLS_ZONE:-wingrc.us}"
records="$tls_dir/records.txt"

echo "_acme-challenge.${CERTBOT_DOMAIN} TXT ${CERTBOT_VALIDATION}" >> "$records"
[ "${CERTBOT_REMAINING_CHALLENGES:-0}" -gt 0 ] && exit 0

start=$(date +%s)
deadline=$(( start + ${TLS_WAIT_SECONDS:-3600} ))
absent_deadline=$(( start + ${TLS_ABSENT_SECONDS:-300} ))
poll="${TLS_POLL_SECONDS:-15}"

fail() {
  # renew.sh prints this file last, so the reason is not buried in
  # certbot's log.
  printf '%s\n' "$@" > "$tls_dir/failure.txt"
  printf '%s\n' "$@" >&2
  exit 1
}

# Not one pipeline: sed's status would stand for nslookup's, and a failed
# lookup would read as "no nameservers found".
ns_out="$(nslookup -type=NS "$zone" 1.1.1.1 2>&1)" || {
  echo "nslookup -type=NS $zone 1.1.1.1 failed:" >&2
  echo "$ns_out" >&2
  exit 1
}
nameservers="$(printf '%s\n' "$ns_out" | sed -n 's/.*nameserver = //p')"
[ -n "$nameservers" ] || { echo "no nameservers found for $zone" >&2; exit 1; }

while :; do
  waiting=""
  absent_names=""
  while read -r name _ value; do
    served=0
    asked=0
    absent=0
    for ns in $nameservers; do
      asked=$(( asked + 1 ))
      out="$(nslookup -type=TXT "$name" "$ns" 2>&1)" || true
      if printf '%s\n' "$out" | grep -qF -- "$value"; then
        served=$(( served + 1 ))
      else
        waiting="$name not on $ns"
        # busybox's line for a name the server says does not exist,
        # anchored to this name so nothing else in the output matches.
        if printf '%s\n' "$out" | grep -qxF -- "** server can't find $name: NXDOMAIN"; then
          absent=$(( absent + 1 ))
        fi
      fi
    done
    [ "$absent" -eq "$asked" ] && absent_names="$absent_names $name"
  done < "$records"

  [ -z "$waiting" ] && exit 0

  now=$(date +%s)
  if [ -n "$absent_names" ] && [ "$now" -ge "$absent_deadline" ]; then
    fail "does not exist on any $zone nameserver (NXDOMAIN from each):$absent_names" \
      "This is not propagation: a record that was added answers within a minute or two." \
      "Likely cause: the record was added in a different zone, or the name field" \
      "held the full name (type it without .$zone). Check the zone page renew.sh" \
      "printed, then run it again: this run's values are void."
  fi
  [ "$now" -lt "$deadline" ] || fail "timed out: $waiting (the name exists; the value is not served yet)"
  sleep "$poll"
done
