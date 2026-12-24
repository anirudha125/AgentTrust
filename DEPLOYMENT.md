# AgentTrust production demo

AgentTrust runs as one FastAPI container. Compose binds privately and starts guided by default. The [public HTTPS demo](https://141.148.198.115:8502/) was verified on Oracle ARM64 and defaults to Live AI Mode. Use the settings for your own host when following this guide.

## Preflight and native build

Use the existing verified SSH configuration with strict host-key checking. Record the running containers and verify both services before deploying. If the VM hosts other services, record their container IDs, start times, and health for the post-deploy comparison.

```sh
uname -m
free -h
df -h "$HOME"
sudo -n docker ps
```

From a separate release directory under `~/AgentTrust/releases`, copy only the root Python files selected by the Dockerfile, `Dockerfile`, `.dockerignore`, `compose.yaml`, `requirements-runtime.txt`, and the frontend npm manifest, lockfile, Vite and TypeScript config, index and source files. Keep the prior Compose file at `~/AgentTrust/compose.yaml`. Omit `.env`, logs, local SQLite files, tests, and frontend dependency and output directories.

```sh
root="$HOME/AgentTrust"
release="$root/releases/react-release"
cd "$release"
docker_at() { sudo -n docker --config "$root/.docker" "$@"; }
docker_at compose config --quiet
docker_at compose build demo
docker_at image inspect agenttrust:react-guided --format '{{.Os}}/{{.Architecture}} UID={{.Config.User}}'
```

Build on the VM where `uname -m` is `aarch64`. The Node stage installs from the lockfile with `npm ci`. The final Python runtime contains the compiled assets, the pinned application dependencies, and the offline evaluation report generated with the build stage's network disabled. [Docker multi-stage builds](https://docs.docker.com/build/building/multi-stage/)

## Preserve the fallback, then replace only AgentTrust

Read the running container's image ID and confirm it is the healthy Streamlit version. Tag that exact image, save the original Compose file, and create an override pointing to the saved tag. Run these backup commands once per rollout with a fresh backup directory. Set interface_ip and browser_host to the existing interface binding and the exact host visitors use.

```sh
backup="$root/rollback-streamlit"
old_image="$(docker_at inspect agenttrust-demo-1 --format '{{.Image}}')"
(umask 077; mkdir "$backup"; cp "$root/compose.yaml" "$backup/compose.yaml")
docker_at tag "$old_image" agenttrust:streamlit-rollback
printf 'services:\n  demo:\n    image: agenttrust:streamlit-rollback\n' > "$backup/image.yaml"

sudo -n env AGENTTRUST_BIND="$interface_ip" AGENTTRUST_BROWSER_HOST="$browser_host" AGENTTRUST_PORT=8502 \
  docker --config "$root/.docker" compose -p agenttrust -f "$release/compose.yaml" \
  up -d --no-build --wait --wait-timeout 100 demo
docker_at inspect agenttrust-demo-1 --format 'health={{.State.Health.Status}} read_only={{.HostConfig.ReadonlyRootfs}} memory={{.HostConfig.Memory}} CPUs={{.HostConfig.NanoCpus}} pids={{.HostConfig.PidsLimit}}'
docker_at exec agenttrust-demo-1 id -u
```

Open [the public dashboard](https://141.148.198.115:8502/) and check [the public API health endpoint](https://141.148.198.115:8502/api/health). Switch to Guided Demo Mode before running this scripted checklist. Verify chat lookup, 300-cent approval, 200-cent rejection, 1,000-cent escalation, cross-merchant denial, the offline report and a second isolated browser session. Recheck other services' health, container IDs, and start times against the preflight values.

From the local `frontend` directory, set `PLAYWRIGHT_PUBLIC_URL` to the public URL and run `npm.cmd run test:browser`. Set `PLAYWRIGHT_CHANNEL=msedge` if using an installed Windows Edge browser. The suite uses synthetic data and saves deployed screenshots in `docs/`.

## Targeted rollback

If the candidate fails any of the deployment checks, restore the saved Compose configuration and Streamlit tag using the same project and published address. Keep the candidate image for diagnosis.

```sh
root="$HOME/AgentTrust"
backup="$root/rollback-streamlit"
sudo -n env AGENTTRUST_BIND="$interface_ip" AGENTTRUST_BROWSER_HOST="$browser_host" AGENTTRUST_PORT=8502 \
  docker --config "$root/.docker" compose -p agenttrust \
  -f "$backup/compose.yaml" -f "$backup/image.yaml" \
  up -d --no-build --wait --wait-timeout 100 demo
```

Verify `/_stcore/health` from outside the VM and recheck any other services on the host. Container replacement discards synthetic sessions in either direction.

The public demo provides anonymous HTTPS workspaces for synthetic data. Use the private loopback CLI for PayPal Sandbox and local loopback FastAPI for live Groq. The guided image starts one FastAPI worker with one CPU, 512 MiB of memory, 128 processes, and a 128 MiB temporary filesystem. Sessions and their data expire or are discarded when the container restarts.

## Public-live HTTPS preparation

The base HTTP configuration stays guided. The public service uses direct Uvicorn TLS with proxy headers disabled, so the app can meter the socket peer. An existing reverse proxy is a separate design choice. Its shared peer address would otherwise collapse visitor allowances. The only network change for this rollout was the approved TCP 80 access for ACME validation. Blogger Engine and SentinelEval are separate deployments.

**Selected certificate.** Use a Let's Encrypt short-lived IP certificate for `141.148.198.115`. Serve HTTPS on the existing TCP 8502 binding. Certbot standalone HTTP-01 needs inbound TCP 80 on the VM public interface at every renewal. It only listens while validating. No additional TLS port or DNS name is needed. Keep the existing guided service for rollback until the external HTTPS checks pass. [Let's Encrypt IP certificates and Certbot](https://letsencrypt.org/2026/03/11/shorter-certs-certbot)

On December 24, 2026, staging validation and trusted issuance succeeded after the approved OCI TCP 80 rule was saved. External browser checks passed over HTTPS. A renewal rehearsal using the staging CA succeeded and the host hook reloaded AgentTrust with the current trusted certificate. The twice-daily timer is enabled. The first scheduled production renewal is still pending.

1. Check approved OCI and host TCP 80 reachability. Install a current Certbot in an isolated environment, and install `deploy/renew-agenttrust-ip.py` as a root-owned executable outside the checkout. Prepare the root-owned TLS directory and pass it as the second hook argument. The hook validates chain, IP and key, stages the files as root:10001 with mode 0640, atomically switches `current`, and restarts only the AgentTrust TLS container after matching its Compose labels and mount.
2. Stage HTTPS guided first with `docker compose -f compose.yaml -f compose.https.yaml up -d --build --wait demo` in the approved test deployment. Set `AGENTTRUST_TLS_DIRECTORY`, `AGENTTRUST_BIND`, `AGENTTRUST_BROWSER_HOST` without scheme or port, and `AGENTTRUST_PORT` to the approved values. Do not run this against the existing live Compose project until the rollout is approved. At port 443 the hostname has no explicit port.
3. Validate the external hostname/IP and certificate trust with a normal browser and HTTPS client, without disabling certificate checks. Verify health, assets, Secure cookie, and the complete guided workflow. The health check verifies the public certificate identity over container loopback using the host name as SNI.
4. The approved two-call read-only synthetic lookup returned HTTP 200 twice with a successful scoped MCP lookup. Both responses reported 100 requests per day and 8,000 tokens per minute for this key/model. Defaults of 40 requests per day and 6,500 reserved tokens per minute leave headroom against those reported ceilings. Check the organization dashboard for any additional or changed limits before activation, and lower the `AGENTTRUST_PUBLIC_*` values if the same key is used elsewhere. [Groq rate limits](https://console.groq.com/docs/rate-limits)
5. Prepare `AGENTTRUST_USAGE_DIRECTORY` as an existing persistent, private directory writable by UID 10001. Back it up and preserve it across replacements. Prepare `AGENTTRUST_GROQ_SECRET_PATH` as a local secret file outside the checkout readable by UID 10001, with no broad access. Compose mounts the key rather than passing it in environment variables. Keep certificate, usage and key paths outside the build context.
6. After verification and rollout approval, add `-f compose.public-live.yaml` after the HTTPS overlay. Set `AGENTTRUST_PUBLIC_HTTPS_VERIFIED=1`, `AGENTTRUST_PUBLIC_QUOTA_REVIEWED=1` and `AGENTTRUST_PUBLIC_LIVE=1`. Live is then the default for new public workspaces. Verify the correct badge, allowance, synthetic review, labelled fallback and reset behavior. Preserve the current image for targeted rollback.

The public serialized input cap is 5,300 bytes. With the 512-token reservation margin and 512-token output limit, a maximum-sized call reserves 6,324 of the 6,500 available rolling-minute tokens. Recent traffic may reduce the space available for history on the next call. In a mocked run with the real public model adapter and MCP subprocess, the initial lookup used 2,705 wire bytes and its follow-up model call used 3,117. The follow-up question used 3,294. The full-list result request fell from 6,988 to 4,422 bytes with compact rows and older history omitted. The tool content itself fell from 2,917 to 1,181 bytes with all 20 payment rows preserved. These are wire bytes measured locally, not provider token counts or live performance results.

For an emergency stop, create `disable-live` in the host usage directory. The dispatch boundary checks it before each new request. Requests already sent finish or time out. No further public provider call starts while the file exists. Status moves to labelled Guided Demo Mode; stale chat submissions must refresh before retrying. Recreating with `AGENTTRUST_PUBLIC_LIVE=0` also disables live. Keep the ledger during a rollback so the same budgets still apply on reactivation. Removing the emergency file resumes live for workspaces that have not explicitly selected guided.

For a targeted rollback to guided HTTPS, keep the same project, image and TLS mount and omit the public-live overlay. On the current VM:

```sh
root="$HOME/AgentTrust"
cd "$root/releases/public-live-80a8ec5"
sudo -n env AGENTTRUST_BIND=10.0.0.29 AGENTTRUST_BROWSER_HOST=141.148.198.115 AGENTTRUST_PORT=8502 \
  AGENTTRUST_TLS_DIRECTORY=/var/lib/agenttrust-tls \
  docker --config "$root/.docker" compose -p agenttrust \
  -f compose.yaml -f compose.https.yaml -f candidate.yaml \
  up -d --no-build --pull never --wait --wait-timeout 100 demo
curl -fsS https://141.148.198.115:8502/api/health
```

Keep the usage directory and renewal timer in place. Container replacement discards active synthetic workspaces.

### Dedicated renewal

Use the pinned ARM64-compatible Certbot container via `deploy/certbot-agenttrust-ip.sh`. Install it root-owned as `/usr/local/sbin/certbot-agenttrust-ip` alongside the reload hook. This keeps its dependencies isolated and requires no Docker socket inside Certbot. Verify the staging challenge before issuance. Set `ACME_EMAIL` for the ACME contact when available.

```sh
sudo install -d -m 0750 -o root -g 10001 /var/lib/agenttrust-tls
sudo --preserve-env=ACME_EMAIL /usr/local/sbin/certbot-agenttrust-ip check 141.148.198.115
sudo --preserve-env=ACME_EMAIL /usr/local/sbin/certbot-agenttrust-ip issue 141.148.198.115
```

Use `/usr/local/sbin/certbot-agenttrust-ip renew 141.148.198.115` in a dedicated twice-daily systemd timer. The wrapper compares the renewed certificate with the installed copy and calls the host reload hook when they differ. This also retries a reload if the certificate was renewed but not installed on a prior run. After the guided TLS container is running, run `sudo /usr/local/sbin/certbot-agenttrust-ip test-reload 141.148.198.115`. It first checks renewal against staging, then reloads the active trusted certificate without installing a staging certificate. Verify the running timer, publicly served certificate identity and expiration, and continued healthy guided operation before enabling live. The hook retains the previous release for rollback. Monitor service health and the short certificate expiry.
