# Stoa

Stoa hosts the web apps that Wardroom agents build. It is one small Python service (aiohttp + the standard
library) that keeps apps on this machine: static sites are served by Stoa itself, services run one container
each under gVisor and are reached through Stoa's reverse proxy. The HTTP contract is `docs/API.md` section 3.

## Run

```sh
cd stoa
python -m stoa            # Python 3.12, needs only: pip install aiohttp
```

Run it as an unprivileged user in the `docker` group, on the host prepared by `ops/provision.sh`. Stoa also
starts without Docker: static apps work, `GET /api/health` reports `"docker": false`, and service deploys are
refused with a 503.

| Variable | Default | Meaning |
|---|---|---|
| `STOA_HOME` | `~/.local/share/stoa` | State, releases, app data, admin token |
| `STOA_BIND` | `127.0.0.1` | Listen address |
| `STOA_PORT` | `7800` | Listen port |
| `STOA_PUBLIC_PORT` | `STOA_PORT` | Port used when building app and preview URLs |
| `STOA_IMAGE` | `wardroom-sandbox:latest` | Image for service containers |
| `STOA_RUNTIME` | `runsc` | Docker runtime; service apps are refused if it is not registered |
| `STOA_NETWORK` | `stoa-apps` | Docker network for service containers |
| `STOA_DOCKER` | `docker` | Docker CLI binary |
| `STOA_MAX_UPLOAD_MB` | `512` | Upload cap; a release may expand to four times this on disk |
| `STOA_HEALTH_TIMEOUT` | `120` | Seconds a new service release has to accept connections on its port |

The admin token is the contents of `$STOA_HOME/token`, created on first start with mode 0600.

```
$STOA_HOME/
  token  state.json  tmp/
  apps/<name>/releases/<n>/     extracted release (mounted at /app for services)
  apps/<name>/data/             persists across releases (mounted at /data)
```

## Routing

The `Host` header decides everything, before any path is considered:

* `localhost`, `127.0.0.1`, `stoa.localhost` - the admin API (`/api/*`, bearer token) and a read-only index at `/`.
* `<app>.localhost` - that app. `p-<id>.localhost` - a preview of a port in an agent sandbox.
* Anything else - 404.

## Deploying

```sh
tar -czf app.tgz -C ./my-app .          # entries are relative to the app root, no wrapping directory
MANIFEST=$(printf '{"kind":"service","start":"node server.js","install":"npm ci","port":3000}' | base64 -w0 | tr '+/' '-_' | tr -d '=')
curl -X PUT "http://localhost:7800/api/apps/my-app/releases" \
  -H "Authorization: Bearer $(cat ~/.local/share/stoa/token)" \
  -H "X-Stoa-Manifest: $MANIFEST" -H "Content-Type: application/gzip" --data-binary @app.tgz
```

What a deploy does:

1. Validates the name and the manifest (unknown fields are rejected), and for services checks Docker and the runtime.
2. Streams the upload to a temp file, enforcing the size cap while reading; the body may be chunked.
3. Extracts it into a staging directory with the checks listed under Security.
4. Under the app's lock: installs the directory as release `n`, records it, makes it live, starts it.
5. Keeps the newest five releases (and always the live one); older ones are deleted.

A service container runs the manifest's `install` command (if any) and then `start` on every boot, with
`PORT`, `STOA_APP` and `STOA_DATA_DIR=/data` set. The deploy call waits until the app accepts TCP connections
on its port. If it does not come up within `STOA_HEALTH_TIMEOUT` (or the container exits), the previous
release is restored and restarted, the failed release is discarded, and the response is the App with
`status: "failed"` and the reason plus the last container log lines in `status_detail`. A first release that
fails is kept, stopped, with status `failed`, so its logs can be read and it can be started again. Release
numbers are never reused. Rollback switches the live release (default: the one before the current) with the
same wait-and-revert behaviour. `start`/`restart` return at once with status `starting`.

A background monitor (every 5 s) derives `status` from `docker inspect` and a TCP probe of the app port:
`starting`, `running`, `crashed` (with log tail), or `stopped` when the user stopped it. When Docker becomes
reachable (including at startup) it removes orphaned `stoa-app-*` containers and recreates missing ones for
apps that should be running. It also drops previews whose sandbox container no longer exists.

Manifest notes: `note` (optional string) becomes the release note. For static apps the service fields must be
absent or empty; for services `spa` must be absent or false. Static apps do not serve dotfiles (except
`.well-known/`).

## Security model

Stoa fronts code written by AI agents, on the user's machine. The boundaries it holds:

* **Admin API isolation.** `/api` exists only on the admin hosts and needs the bearer token (constant-time
  compare). App and preview hosts never reach it, whatever the path; unknown hosts get a 404, which also
  covers DNS rebinding. The API uses no cookies and sends no CORS headers, so a page served by an app cannot
  drive it from a browser. App content is never served on the admin origin.
* **Containers.** Service apps always run under the configured runtime (gVisor), with all capabilities
  dropped, `no-new-privileges`, and pid, memory and CPU limits, on a network where containers cannot reach
  each other; `ops/firewall.sh` keeps them away from the host and private ranges. Docker is invoked with argv
  lists, never through a shell. App names, env keys and values are validated before they reach a command line.
* **Uploads.** Size-capped while streaming. Extraction accepts only files, directories and links; rejects
  absolute paths, `..`, backslashes and special files; caps the decompressed stream, total bytes, entry count
  and tar metadata records; writes every file before creating any link, then requires each symlink to resolve
  inside the release. This holds independently of `tarfile`'s own `data` filter, which is applied as well.
* **Static serving.** Each request path is fully resolved and must stay inside the live release directory.
  Static releases are never mounted into a container, so nothing can alter them after extraction.
* **Proxy.** The only addresses ever contacted are container IPs that `docker inspect` reports for a
  registered app or preview; the request contributes a path and query, never a host. Previews are limited to
  containers named `wardroom-sbx-*`. Client-supplied `X-Forwarded-*` headers are replaced. The upstream client
  keeps no cookies between requests.

Known limits: apps share the `localhost` registrable domain, so they are isolated from each other only as far
as the browser isolates subdomains; apps and previews are reachable by anything that can connect to the
listen address, without authentication; a release directory is writable by its own service container.

## Tests

```sh
python -m pytest stoa/tests -q        # from the repository root; needs aiohttp and pytest, not Docker
```

The suite uses an in-memory fake for the Docker wrapper, a fake `docker` executable for the wrapper itself,
and local aiohttp servers as proxy upstreams.
