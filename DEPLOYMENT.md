# AgentTrust production demo

AgentTrust runs as one guided FastAPI container. Compose binds privately by default. The portfolio demo at [http://141.148.198.115:8502/](http://141.148.198.115:8502/) was verified on Oracle ARM64. Use the settings for your own host when following this guide.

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

Open [the public dashboard](http://141.148.198.115:8502/) and check [the public API health endpoint](http://141.148.198.115:8502/api/health). Verify chat lookup, 300-cent approval, 200-cent rejection, 1,000-cent escalation, cross-merchant denial, the offline report and a second isolated browser session. Recheck other services' health, container IDs, and start times against the preflight values.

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

The public demo is an anonymous HTTP workspace for synthetic data. Use the private loopback CLI for PayPal Sandbox and local loopback FastAPI for live Groq. The guided image starts one FastAPI worker with one CPU, 512 MiB of memory, 128 processes, and a 128 MiB temporary filesystem. Sessions and their data expire or are discarded when the container restarts.
