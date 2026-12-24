#!/usr/bin/env bash
# Run a short-lived, isolated Certbot container. Install this wrapper root-owned.
set -euo pipefail
umask 077

action="${1:?Use check, issue, renew, or test-reload}"
ip="${2:?Expected public IPv4 address}"
[[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
state=/etc/agenttrust-letsencrypt
lineage="$state/live/agenttrust-ip"
tls=/var/lib/agenttrust-tls
install -d -m 0700 "$state"
exec 9>"$state/.agenttrust-certbot.lock"
flock 9

certbot() {
  docker run --rm --network host --mount "type=bind,src=$state,dst=/etc/letsencrypt" \
    certbot/certbot:v5.4.0 "$@"
}

publish() {
  RENEWED_LINEAGE="$lineage" /usr/local/sbin/renew-agenttrust-ip "$ip" "$tls"
}

case "$action" in
  check|issue)
    args=(certonly --standalone --preferred-challenges http --cert-name agenttrust-ip
          --ip-address "$ip" --preferred-profile shortlived --non-interactive --agree-tos)
    if [[ -n "${ACME_EMAIL:-}" ]]; then
      args+=(--email "$ACME_EMAIL")
    else
      args+=(--register-unsafely-without-email)
    fi
    if [[ "$action" = check ]]; then
      certbot "${args[@]}" --dry-run
    else
      certbot "${args[@]}"
      publish
    fi
    ;;
  renew)
    certbot renew --cert-name agenttrust-ip
    # A successful renewal may have happened on a prior run whose reload failed.
    if ! cmp -s "$lineage/fullchain.pem" "$tls/current/fullchain.pem"; then
      publish
    fi
    ;;
  test-reload)
    certbot renew --cert-name agenttrust-ip --dry-run
    publish
    ;;
  *)
    echo "Unrecognized AgentTrust certificate operation." >&2
    exit 2
    ;;
esac
