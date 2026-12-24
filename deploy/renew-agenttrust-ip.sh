#!/usr/bin/env bash
# Certbot deploy hook. Install a root-owned copy outside the source checkout.
set -euo pipefail
umask 077

ip="${1:?Expected the public IPv4 address}"
tls_directory="${2:?Expected AgentTrust's root-owned TLS mount directory}"
lineage="${RENEWED_LINEAGE:?Run as a Certbot deploy hook}"
container=agenttrust-demo-1
[[ "$tls_directory" = /* && "$tls_directory" != / && -d "$tls_directory" && ! -L "$tls_directory" ]]
[[ "$(stat -c %u "$tls_directory")" = 0 ]]
exec 9>"$tls_directory/.renew.lock"
flock 9

openssl verify -purpose sslserver -verify_ip "$ip" -untrusted "$lineage/fullchain.pem" "$lineage/fullchain.pem" >/dev/null
openssl x509 -in "$lineage/fullchain.pem" -checkend 3600 -noout >/dev/null
[[ "$(openssl x509 -in "$lineage/fullchain.pem" -pubkey -noout)" = "$(openssl pkey -in "$lineage/privkey.pem" -pubout)" ]]

previous="$(readlink "$tls_directory/current" || true)"
if [[ -n "$previous" ]]; then
  [[ "$previous" =~ ^release\.[A-Za-z0-9]+$ && -d "$tls_directory/$previous" ]]
fi

identity="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}/{{index .Config.Labels "com.docker.compose.service"}}' "$container" 2>/dev/null || true)"
[[ -z "$identity" || "$identity" = agenttrust/demo ]]
mounted="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/run/agenttrust-tls"}}{{.Source}}{{end}}{{end}}' "$container" 2>/dev/null || true)"
if [[ "$mounted" != "$tls_directory" && -n "$previous" ]]; then
  echo "AgentTrust is not using this TLS mount. Refusing to restart it." >&2
  exit 1
fi

install -d -m 0750 -o root -g 10001 "$tls_directory"
release="$(mktemp -d "$tls_directory/release.XXXXXXXX")"
chown root:10001 "$release"
chmod 0750 "$release"
install -m 0640 -o root -g 10001 "$lineage/fullchain.pem" "$release/fullchain.pem"
install -m 0640 -o root -g 10001 "$lineage/privkey.pem" "$release/privkey.pem"

select_release() {
  ln -s -- "$1" "$tls_directory/.next"
  mv -Tf -- "$tls_directory/.next" "$tls_directory/current"
}

healthy() {
  local i
  for ((i=0; i<20; i++)); do
    if docker exec "$container" python public_guided.py --healthcheck >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

select_release "${release##*/}"
if [[ "$mounted" = "$tls_directory" ]]; then
  if ! docker restart --time 15 "$container" >/dev/null || ! healthy; then
    if [[ -n "$previous" ]]; then
      select_release "$previous"
      docker restart --time 15 "$container" >/dev/null
      healthy
    fi
    echo "AgentTrust failed renewed-certificate health verification." >&2
    exit 1
  fi
fi
