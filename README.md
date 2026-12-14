# Tickbase

The market-data service shared by AsisTrader and future apps (see [GLOSSARY.md](GLOSSARY.md)). It owns market facts only: what an Instrument *means* to an App stays in that App. Background: AsisTrader ADRs [0002](https://github.com/ferpar/asistrader/blob/master/docs/adr/0002-adjusted-closes-for-measurement.md), [0004](https://github.com/ferpar/asistrader/blob/master/docs/adr/0004-market-data-is-a-separate-service.md), [0005](https://github.com/ferpar/asistrader/blob/master/docs/adr/0005-market-data-behind-a-port-with-two-adapters.md); here, [ADR 0001](docs/adr/0001-procrastinate-for-background-jobs.md).

## API

Everything is under `/v1`. Requests carry the App's key in the `X-App-Key` header; a missing or unknown key gets `401`.

### `POST /v1/quotes`

The latest Quote for each Symbol. Quotes come live from Yahoo, are cached in-process for 60 seconds, and are never stored.

```http
POST /v1/quotes
X-App-Key: <key>
Content-Type: application/json

{"symbols": ["SAN.MC", "^GSPC", "NOPE"]}
```

```json
{
  "quotes": {
    "SAN.MC": {"price": 4.512, "currency": "EUR"},
    "^GSPC": {"price": 6050.25, "currency": "USD"}
  },
  "errors": {
    "NOPE": {"error": "no_price"}
  }
}
```

- Symbols are upper-cased and deduplicated; each appears in exactly one of `quotes` or `errors`.
- `error` is `no_price` (Yahoo has no price: unknown, delisted, or not traded yet) or `fetch_failed` (the call to Yahoo failed; retrying may help). Errors are not cached.
- `currency` can be `null` if Yahoo's metadata lookup failed.
- At most 500 Symbols per request (`422` beyond that).

### `GET /v1/status`

Health, **without** authentication, so Docker and Coolify health checks need no key. It reveals nothing beyond the version and whether the queue is reachable. Always `200` while the api is up:

```json
{"status": "ok", "version": "0.1.0", "queue": "ok"}
```

`status` is `degraded` and `queue` is `unavailable` when the database can't be reached or the queue's tables are missing. Later tickets add sync details here; anything that reveals what Apps track should go behind the key.

## App keys

Each App gets a random key. Tickbase stores only its SHA-256 digest, in `APP_KEYS`:

```
APP_KEYS=asistrader:<sha256 hex>,portfolio:<sha256 hex>
```

Generate a key and its entry (from a checkout with the venv, or inside the running api container):

```bash
python -m tickbase.auth asistrader
```

It prints the key (give it to the App, e.g. as AsisTrader's market-data key setting) and the `asistrader:<digest>` entry for `APP_KEYS`. To rotate a key, add a second entry under a new name (e.g. `asistrader-2`), switch the App over, then remove the old one. A malformed `APP_KEYS` (for instance a plain key instead of its digest) stops the api at startup; an empty one rejects every request.

## Deploying on Coolify

Tickbase is its own Coolify resource, deployed from this repo's `docker-compose.yml`. It has **no public domain**: Apps reach it over Coolify's shared Docker network.

1. **New resource** → this repository → build pack **Docker Compose**, compose file `docker-compose.yml`.
2. **No domain.** Leave the domain of every service empty (`tickbase-api` included). Nothing in the compose file publishes ports.
3. **Advanced → "Connect to predefined network"**: enable it, so the services join the destination's shared network. AsisTrader's resource must be on the same network: enable the option on AsisTrader's resource too if it isn't already.
4. **Environment variables** (Coolify creates them from the compose file):
   - `APP_KEYS`: the `name:digest` entries (see above).
   - `POSTGRES_PASSWORD`: set a strong one **before the first deploy**. Postgres applies it only when it creates the volume; changing it later requires `ALTER USER` inside the database.
   - `WEB_CONCURRENCY` (default `1`) and `MALLOC_ARENA_MAX` (default `2`): leave as is on a 2 GB host.
5. **Deploy.** The api applies the migrations (procrastinate's and Tickbase's) and starts; the worker starts once the api is healthy. Check that all three services are healthy, and that the worker's log shows `Starting worker on all queues`.
6. **Find and verify the hostname.** On the predefined network Coolify may prefix or suffix container names (typically `<service>-<resource uuid>`), so check the real name rather than assuming `tickbase-api`:
   ```bash
   docker ps --format '{{.Names}}' | grep tickbase-api
   # from inside AsisTrader's backend container:
   docker exec <asistrader backend container> curl -s http://<that name>:8000/v1/status
   ```
   Use whichever name answers with `{"status": "ok", ...}` (the bare service name `tickbase-api` may also resolve; prefer the full container name if both do, since it can't collide with another resource).
7. **Give it to AsisTrader** as `MARKET_DATA_URL=http://<verified hostname>:8000`, plus the App key from step 4, and record the verified hostname here:

   > Verified hostname: _not yet deployed_

The compose services are named `tickbase-*` because, on the shared network, service names from every attached resource share one DNS space; a plain `db` would collide with AsisTrader's.

## Development

See [CLAUDE.md](CLAUDE.md) for commands and architecture.
