# Tickbase

Tickbase is the market-data service that AsisTrader and future apps share: it keeps market facts fresh and serves them to Apps over an API.

**Instrument**:
A tradable security or index that Tickbase keeps market data for.
_Avoid_: ticker, asset

**Symbol**:
The identifier of an Instrument (e.g. `SAN.MC`, `^GSPC`), and its identity across Tickbase and every app. A rename is a rare manual operation.

**TradingView Code**:
An Instrument's identifier on TradingView, `EXCHANGE:SYMBOL` (e.g. `BME:SAN`, `NYSE:BRK.B`). Derived from the Symbol and Yahoo's exchange code, never fetched from TradingView.

**Override**:
An operator's value for one of an Instrument's facts (ISIN, TradingView Code, description). It wins over the derived or fetched value and survives refreshes.

**Daily Bar**:
One *finished* session's prices for an Instrument: open, high, low, raw close, adjusted close, volume.
_Avoid_: candle, row

**Quote**:
The latest price of an Instrument, possibly mid-session, with the time it was taken. Tickbase keeps each Tracked Instrument's latest Quote, refreshed hourly on weekdays, and serves only the one it keeps.
_Avoid_: live price, current price

**Split**:
A corporate action that changes an Instrument's number of shares by a ratio (new shares per old share: 2 for 2-for-1, 0.1 for a 1-for-10 reverse split) from a date. Stored closes are already split-adjusted.
_Avoid_: stock split event, corporate action (which also covers dividends)

**Restatement**:
Re-fetching an Instrument's whole stored range and replacing it in one transaction, because a new Split or a dividend changed every earlier bar's price basis at the provider. All or nothing: never half-restated.
_Avoid_: backfill, refresh

**FX Rate**:
A currency's daily close against USD (USD per unit), from the provider's `<CCY>USD=X` pair. USD is the anchor (always 1); a sub-unit currency such as GBp (1 GBP = 100 GBp) has no pair of its own and is derived from its parent.
_Avoid_: exchange rate table, forex price

**Tracked Instrument**:
An Instrument an app asked Tickbase to keep fresh from a given date.

**History Floor**:
The date from which Tickbase keeps every Tracked Instrument's Daily Bars, whatever date an App asked for (or the listing date, if later). An App's date only matters when it is earlier.
_Avoid_: lookback, history depth

**Tracked currency**:
A currency whose FX Rates Tickbase keeps fresh from a given date: asked for by an App, or the currency of a Tracked Instrument (from that Instrument's date). Sub-units are tracked as their parent.

**First load**:
Loading a newly Tracked Instrument's history from the date the App asked for (the Nightly Run deepens it to the History Floor afterwards). Until it finishes, the Instrument is *pending*.

**Stale**:
A Tracked Instrument that has received no new Daily Bars for about 10 trading days. The Nightly Run checks it about weekly instead of nightly; its history is never deleted.

**Nightly Run**:
The nightly refresh, around 05:00 UTC from Tuesday to Saturday: one sync job per Tracked Instrument and per tracked currency fills the gap up to the last finished session; an Instrument's job then deepens its history by one 5-year window towards the History Floor.
_Avoid_: cron, batch

**Throttle**:
Yahoo refusing Tickbase's requests for a while because there were too many ("Too Many Requests"). It says nothing about the Symbol asked for. While throttled, Tickbase *backs off*: it pauses its Yahoo syncs (5 minutes, doubling with each throttle in a row, up to 2 hours) and resumes them afterwards.
_Avoid_: rate-limit error, ban

**App**:
A client application of Tickbase, identified by its key.
