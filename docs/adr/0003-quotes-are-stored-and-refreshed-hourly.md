# Quotes are stored and refreshed hourly, never fetched while a request waits

`/v1/quotes` fetched every Quote from Yahoo while the request waited: `yf.download` in chunks of 30, one download at a time per process. AsisTrader's request for its whole universe (about 277 Symbols) took about 28 s and timed out more than once. Apps can live with a Quote up to about an hour old (AsisTrader ADR 0010), so Tickbase keeps the latest Quote of every Tracked Instrument, with the time it was taken, refreshes them all every hour on weekdays in its worker, and answers `/v1/quotes` only from what it keeps. A requested Symbol with no Quote yet is answered as unpriced and a one-off refresh of it is queued, so its first Quote follows within seconds. This reverses "a Quote is never stored" (GLOSSARY.md, AsisTrader ADR 0004).

## Considered Options

- **Keep fetching on request, with a longer cache**: the first request after each expiry still waits on Yahoo for the whole batch.
- **Each app stores Quotes itself**: every app would copy market data and run its own Yahoo traffic, which Tickbase exists to prevent.
- **Refresh only during each exchange's session**: fewer Yahoo calls, but it needs an exchange calendar Tickbase doesn't have. Outside its session a Symbol's latest price is its close anyway, so an hourly refresh all day on weekdays is simpler and costs about 30 s an hour.
