# stent

A small, fast HTTP proxy with a config you can remember. One file of settings, one binary under a megabyte, written in
[Blood](https://github.com/anomalyco/blood).

```
:8080
app.localhost    -> 3000
api.localhost    -> 3001 3002
localhost/files  -> ./public
```

```
blood build stent.main -o ./stent
./stent                  # reads stent.conf in the current folder
./stent other.conf
./stent check            # checks the config and exits
```

Save the config and stent picks it up. If there is a mistake in it, stent names the line and keeps working with the old
settings.

> [!WARNING]
> stent is a first version and Blood itself is pre-alpha. Use it for local development, or behind something that handles
> HTTPS. Its tests pass on macOS (arm64) and Linux (arm64 and x86-64).

## Config

```
:8080                               # listen for this computer only
*:8081                              # listen on every address

app.localhost    -> 3000            # a port on this computer
api.localhost    -> 3001 3002       # two copies share the load
*.example.com    -> 10.0.0.7:3000   # any subdomain, another computer
localhost/api    -> 3000 strip      # /api/users arrives as /users
localhost/files  -> ./public        # a folder
shop.localhost   -> ./dist spa      # a folder, unknown pages get index.html
*                -> 4000            # everything else

threads 4                           # optional
log                                 # optional
trust 10.0.0.5 172.17.0.0/16        # optional, proxies on other computers
```

- **The most exact route wins**: first by host, then by the longest path. `/api` does not match `/apis`. Order does not
  matter.
- **The path and `Host` arrive unchanged** unless the route says `strip`. Only `.` and `..` in a path are resolved first,
  so nothing can step out of its route.
- **A folder** never sees the path of its route: `/files/a.txt` is `./public/a.txt`. Folders are relative to the config
  file.
- **A host name** such as `app:3000` is looked up once, when the config is read.
- **`spa`** answers unknown pages with `index.html`. A missing `/app.js` is still 404.
- **`log`** prints a line per request:
  `2026-12-30 22:13:05 127.0.0.1 GET app.localhost/x?y=1 200 1234B 12ms localhost:3000`
- **`trust`** lists the addresses of proxies in front of stent. `X-Forwarded-For`, `X-Forwarded-Proto` and
  `X-Forwarded-Host` are believed only when they come from those addresses or from this computer. Do not list addresses
  your visitors can have.
- **`threads`** is 1 by default, which is enough for about 70,000 small requests per second. Raise it if stent fills a
  whole core or serves files from a slow disk. It changes after a restart.

## What it does without asking

- WebSocket, server-sent events and large files are streamed.
- There is no time limit for an answer, so a breakpoint in a debugger does not turn into an error. The wait ends when the
  client leaves.
- The least busy copy gets the request. A copy that fails rests for 5 seconds and the request goes to the next one. A
  `POST` or `PATCH` that was already partly sent is never sent twice.
- A port is tried on both `127.0.0.1` and `::1`, so it does not matter which one your dev server chose.
- Apps get `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`. Values from a proxy on the same computer, such
  as Caddy or cloudflared, are kept. Anyone else's are replaced, see `trust`.
- Hidden files such as `.env` and `.git` are never served, except `.well-known`. Symbolic links inside a folder are
  followed.
- `Ctrl+C` stops at once. `kill -QUIT` finishes the requests in progress first.

## Compared with others

The same job, three hosts and a folder, takes 4 lines in stent, 12 in Caddy and 38 in nginx. All three were run and
gave the same answers.

| One core each | stent | nginx 1.30 | HAProxy 3.4 | Traefik 3.8 | Caddy 2.11 |
|---|---:|---:|---:|---:|---:|
| 1 KB replies per second | 67,000 | **74,000** | 62,000 | 34,000 | 26,000 |
| Processor time per 1 KB reply | 14 µs | **13 µs** | 15 µs | 28 µs | 37 µs |
| Processor time per 256 KB reply | **61 µs** | **61 µs** | 106 µs | 91 µs | 100 µs |
| Memory, idle | **2.7 MB** | 4.8 MB | 11 MB | 88 MB | 41 MB |
| Memory, after the load | 16 MB | **9 MB** | 13 MB | 120 MB | 54 MB |
| Program size | **0.9 MB** | **0.9 MB** | 4.4 MB | 204 MB | 49 MB |

Apple M5 Pro, macOS 27.2, plain HTTP over loopback, 64 connections kept open by two copies of `ab`, middle of three runs
of 2 seconds for 1 KB and the average of two for 256 KB. Caddy and Traefik use every core unless told otherwise, so out
of the box they answer more requests than this table shows. nginx was built without TLS and compression; packaged builds
are larger.

**Where stent is better:** the shortest config, and no surprises for local work. It listens to this computer only by
default, applies the config on save (so do Traefik and `caddy run --watch`), passes WebSocket and event streams without
settings, and finds dev servers on `::1` by itself.

**Where the others are better:**

- All four handle HTTPS and HTTP/2. stent does neither, so it cannot face the internet alone.
- All four can compress replies. nginx and HAProxy can also cache them.
- Caddy gets and renews certificates by itself. Traefik finds containers by itself.
- All four can look up host names again. HAProxy, Caddy and Traefik can check the health of apps in advance.
- They have years of production use. stent has none.

HTTPS is missing on purpose for now: Blood's own TLS is marked as early pre-alpha and unaudited.

## Tests

```
blood check && blood lint && blood test
blood build stent.main -o ./stent && python3 e2e.py
```

Needs [Blood](https://github.com/anomalyco/blood) 0.0.28.

## License

MIT
