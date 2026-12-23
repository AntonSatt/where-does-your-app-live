# Where does your app live?

Paste a domain. See who owns the servers behind it, and whether it's really
European.

"Our servers are in Stockholm" and "our data is in Europe" are not the same
thing. A US company falls under the US CLOUD Act wherever its servers stand,
and a CDN in front of your app decrypts every request on its own network.
This app follows a domain through DNS to the networks that actually serve it
and tells you who owns them.

**Try it live:** <https://wdyal.antonsatt.com>, on K3s on Oracle Cloud's free
tier, deployed with Argo CD. Oracle is a US company, so the app rates its own
home as US-owned: the owner decides, not where the servers stand. The first
version ran European all the way, on Kubernetes on UpCloud in Warsaw, deployed
with Ankra.

## What it checks

1. **DNS:** the CNAME chain and the public IPv4 and IPv6 addresses. The chain
   often names the platform outright (`*.cloudfront.net`, `*.vercel-dns.com`,
   `*.azurefd.net`, `*.eu-north-1.elb.amazonaws.com`).
   The app asks a public resolver directly, never the server's own, so it
   sees a domain the way the internet does. It never connects to the
   domain's servers or fetches anything from them.
2. **Network owner:** each address is looked up in
   [RIPEstat](https://stat.ripe.net/docs/data-api/): which network (ASN)
   announces it, who holds that network and where it is registered.
3. **Parent company:** a curated table maps the networks that matter to the
   company behind them, and a network the table doesn't list is still
   recognised by a known company's name ("Akamai International B.V.") or
   by the domain of its abuse address, which usually belongs to the parent
   company even when the network has a subsidiary's name.
   Registration country alone misleads: Akamai registers networks in the
   Netherlands and Cloudflare in London, but both are US companies. Unknown
   networks fall back to the registration country, and the verdict says so.
4. **Region:** addresses are matched against the IP ranges AWS and Google
   Cloud publish, so "AWS" becomes "AWS eu-north-1 (Stockholm)".
5. **Verdict:**

   | Verdict | Meaning |
   |---|---|
   | European | Every company we can see in the path is based in Europe |
   | US front door | A US-owned CDN terminates HTTPS in front; the origin is hidden |
   | US-owned | US-owned infrastructure serves it, whatever the region |
   | Outside Europe | Owned by a company outside Europe and the US |
   | Unknown | No public addresses, or owners we can't place |

Ownership decides the verdict, not IP geolocation. CDNs use anycast, so their
addresses are "everywhere", and a location says nothing about who can be
compelled to hand over data.

This is a best-effort technical check, not legal advice. Anything behind a
CDN is invisible from the outside, and the verdict says so instead of
guessing.

## Run it

Python 3.12 or later.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m app            # http://localhost:8000, or set PORT
```

The app is a plain ASGI app (`app.main:app`) that listens on `$PORT`
(default 8000), needs no secrets, and answers `GET /healthz` for health
checks. Postgres is optional (see below). It makes outbound HTTPS calls to
stat.ripe.net, ip-ranges.amazonaws.com and www.gstatic.com, and DNS lookups.

Domain lookups go straight to public resolvers on port 53: Quad9's
unfiltered service (9.9.9.10 and 149.112.112.10) unless `DNS_SERVERS` lists
others, as comma-separated IP addresses. The server's own resolver would
answer for names the public internet doesn't have, like Kubernetes services
or a cloud provider's internal network, and let anyone probe which exist.
On a network that blocks outgoing DNS, point `DNS_SERVERS` at a resolver
that network allows. Local and reserved names (`.local`, `.internal`,
`.arpa` and the like) are turned away before any lookup.

## Tonight's board

Every domain someone checks lands on a shared list with its verdict, so a
room full of people can see where all their apps live. IP addresses never go
on the board (one could be someone's home connection), and neither do names
without public servers.

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | unset | Postgres connection string. Unset means the board lives in memory: each replica keeps its own list and a restart empties it. |
| `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`, `PGSSLMODE` | unset | The standard Postgres variables, used when `DATABASE_URL` is not set and `PGHOST` is. |
| `BOARD_WINDOW_HOURS` | `12` | How far back the board looks. |

With a database configured, the app creates its one table at startup.
Replicas that start together take turns through an advisory lock. The same
step runs on its own as a migration, for platforms that run one before the
app starts:

```bash
python -m app.migrate
```

Every lookup is kept; the board shows the latest one per domain. If Postgres
is unreachable at startup the app retries for a while, then falls back to
memory and says so on the page, so lookups keep working either way.

### History

Below the board, the page keeps the long view: how many lookups and domains
since the first one, the domains checked per day for the last 14 days (UTC,
each domain counted once with its last verdict of the day; open a day to see
which domains they were), and the domains whose verdict has changed. A change is the reason to keep history at all: a
company that moves off AWS, or puts Cloudflare in front, shows up there.
Changes to or from "unknown" don't count, since that usually means a lookup
that half failed rather than a move. Only what goes on the board is kept, so
`board=false` lookups never reach the history either.

To try it locally with Postgres:

```bash
docker run -d --rm --name wdyal-pg -p 127.0.0.1:55432:5432 \
    -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17-alpine
DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres .venv/bin/python -m app
```

## API

```bash
curl "http://localhost:8000/api/lookup?domain=example.com"
curl "http://localhost:8000/api/board"
curl "http://localhost:8000/api/history"
```

`/api/lookup` takes a domain, a URL or an IP address. It returns the verdict,
the CNAME chain, the platforms recognised in it and one entry per address with
owner, ASN, country and region. Results are cached for five minutes, RIPEstat
answers for hours. Every lookup goes on the public board unless you add
`board=false`; the page has a checkbox for it next to the search box.

`/api/board` returns the latest verdict per domain checked within the window,
the count per verdict, and where the board is stored (`postgres` or
`memory`).

`/api/history` returns the totals since the first lookup, one row per day
with lookups in the last 14 days (the count per verdict and up to 50 of the
day's domains, most recently checked first), and the
latest change per domain whose verdict moved, newest first. Answers are
reused for 30 seconds, and a lookup on the same replica clears them.
Interactive docs at `/api/docs`.

## Tests

```bash
.venv/bin/pytest                         # offline
.venv/bin/python scripts/check_owners.py # verify the owner table against RIPEstat
```

The Postgres tests run when `TEST_DATABASE_URL` points at a database, for
example the container above. They work in a throwaway schema and drop it
afterwards. One of them holds the history's SQL to the same answer as the
in-memory version.

GitHub Actions runs `pytest` with a database for every pull request, then
builds the ARM64 image and starts it. A push to `main` also publishes that
image, `ghcr.io/antonsatt/where-does-your-app-live`, with the commit as its
tag.

## Roadmap

- **Deep scan:** fetch the page and check every third-party host it loads
  (fonts, analytics, scripts, CDNs). A "European" site often pulls half of
  itself from the US. This runs as a background job: a queue, workers that
  scale out, and the results next to the board in Postgres. Fetching user-supplied URLs needs
  an SSRF guard first (public addresses only, no redirects into private
  ranges, size and time limits).
- **Shared cache:** Redis behind the same interface as the in-process cache,
  so every replica shares one set of lookups.

## Data and credits

- [RIPEstat Data API](https://stat.ripe.net/docs/data-api/) by the RIPE NCC
- GeoLite2 data created by [MaxMind](https://www.maxmind.com), via RIPEstat
- [AWS IP address ranges](https://docs.aws.amazon.com/vpc/latest/userguide/aws-ip-ranges.html)
  and [Google Cloud IP ranges](https://www.gstatic.com/ipranges/cloud.json)

## License

MIT
