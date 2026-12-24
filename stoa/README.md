# Stoa

Stoa hosts the web apps that Wardroom agents build. It is one small Python service (aiohttp + the standard
library) that keeps apps on this machine: static sites are served by Stoa itself, services run one container
each (under gVisor where the engine has it) and are reached through Stoa's reverse proxy. The HTTP contract is
`docs/API.md` section 3.

## Run

```sh
cd stoa
python -m stoa            # Python 3.11+, needs only: pip install aiohttp
```

Normally the Wardroom launcher starts it (`./wardroom start`). It runs on Linux, macOS and Windows, as an
unprivileged user who may use the container engine (on Linux: a member of the `docker` group). What it can host
depends on the machine, and `GET /api/health` reports it (`docker`, `runtime`, and an `isolation` sentence):

* **Docker Engine with gVisor** (a Linux host prepared by `ops/provision.sh`): service apps run under `runsc`.
* **Any other engine** (Docker Engine or Desktop without gVisor, OrbStack, Colima, Podman): service apps run under
  the engine's default runtime, with the same hardening flags but a kernel shared with the host or the engine's VM.
  Stoa creates the `stoa-apps` network itself if nobody has; no host firewall rules cover it.
* **No engine**: static apps work, `"docker": false`, and service deploys are refused with a 503.

| Variable | Default | Meaning |
|---|---|---|
| `STOA_HOME` | Linux `~/.local/share/stoa`, macOS `~/Library/Application Support/Stoa`, Windows `%LOCALAPPDATA%\Stoa` | State, releases, app data, admin token |
| `STOA_BIND` | `127.0.0.1` | Listen address |
| `STOA_PORT` | `7800` | Listen port |
| `STOA_PUBLIC_PORT` | `STOA_PORT` | Port used when building app and preview URLs |
| `STOA_IMAGE` | `wardroom-sandbox:latest` | Image for service containers |
| `STOA_RUNTIME` | `auto` | `auto`: `runsc` when the engine has it registered, otherwise the engine's default runtime. `default`: always the engine's default. Any other value names a runtime that must be registered: service apps are refused without it, never run under another |
| `STOA_NETWORK` | `stoa-apps` | Engine network for service containers |
| `STOA_DOCKER` | `docker`, or `podman` when `docker` is not installed and `podman` is | Container engine CLI |
| `STOA_PUBLISH` | `1` on macOS and Windows and when the engine is Podman, else `0` | `1`: publish each app's port on a random loopback port (`-p 127.0.0.1::<port>`) and proxy to that, for hosts that cannot reach container addresses. Previews are unavailable in this mode (`POST /api/previews` answers 501). On Linux set it to `1` for a rootless or VM-based Docker |
| `STOA_MAX_UPLOAD_MB` | `512` | Upload cap; a release may expand to four times this on disk |
| `STOA_HEALTH_TIMEOUT` | `120` | Seconds a new service release has to accept connections on its port |

On an install that people sign in to, Stoa takes these from Wardroom's settings ([docs/SHARED.md](../docs/SHARED.md)): `WARDROOM_OIDC_ISSUER` (which one it
is), `WARDROOM_APPS_URL`, `WARDROOM_PUBLIC_URL`, `WARDROOM_PORT`; and `STOA_CORE_URL` if Wardroom is not on this machine's loopback.

Its service apps start only on Linux, and only once `ops/firewall.sh` is seen to be in force (`walls.py`).

The admin token is the contents of `$STOA_HOME/token`, created on first start (mode 0600 where the OS has file modes).

```
$STOA_HOME/
  token  gate-key  state.json  tmp/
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

1. Validates the name and the manifest (unknown fields are rejected), and for services checks the engine and the runtime.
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

A background monitor (every 5 s) derives `status` from `docker inspect` and a TCP probe of the app port (of its
published loopback port under `STOA_PUBLISH=1`):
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
* **Containers.** Service apps always run with all capabilities dropped, `no-new-privileges`, and pid, memory
  and CPU limits. On a host prepared by `ops/provision.sh` they also run under gVisor, on a network where
  containers cannot reach each other, and `ops/firewall.sh` keeps them away from the host and private ranges.
  Elsewhere the runtime is the engine's default and no firewall rules apply: the kernel boundary is the engine's
  (on macOS and Windows, its Linux VM), and the network Stoa creates only has inter-container traffic turned off
  where the engine supports that option. A runtime set by name in `STOA_RUNTIME` is never substituted. The engine
  is invoked with argv lists, never through a shell. App names, env keys and values are validated before they
  reach a command line.
* **Uploads.** Size-capped while streaming. Extraction accepts only files, directories and links; rejects
  absolute paths, `..`, backslashes and special files; caps the decompressed stream, total bytes, entry count
  and tar metadata records; writes every file before creating any link, then requires each symlink to resolve
  inside the release. This holds independently of `tarfile`'s own `data` filter, which is applied as well.
* **Static serving.** Each request path is fully resolved and must stay inside the live release directory.
  Static releases are never mounted into a container, so nothing can alter them after extraction.
* **Proxy.** The only addresses ever contacted are container IPs that `docker inspect` reports for a
  registered app or preview or, under `STOA_PUBLISH=1`, `127.0.0.1` on the port `docker port` reports for a
  registered app; the request contributes a path and query, never a host. Previews are limited to
  containers named `wardroom-sbx-*`. Client-supplied `X-Forwarded-*` headers are replaced. The upstream client
  keeps no cookies between requests.

* **Who may open an app**, where people sign in, is asked of Wardroom on every request (`gate.py`; docs/ARCHITECTURE.md, section 8).

Known limits, on an install for one user: apps share the `localhost` registrable domain, so they are isolated from each other only as far
as the browser isolates subdomains; apps and previews are reachable by anything that can connect to the
listen address, without authentication; under `STOA_PUBLISH=1` each service app is also reachable directly on
its published loopback port by any program on this computer; a release directory is writable by its own service
container.

## Tests

```sh
python -m pytest stoa/tests -q        # from the repository root; needs aiohttp and pytest, not Docker
```

The suite uses an in-memory fake for the Docker wrapper, a fake `docker` executable for the wrapper itself,
and local aiohttp servers as proxy upstreams.
