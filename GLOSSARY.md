# Tickbase

Tickbase is the market-data service that AsisTrader and future apps share: it keeps market facts fresh and serves them to Apps over an API.

**Instrument**:
A tradable security or index that Tickbase keeps market data for.
_Avoid_: ticker, asset

**Symbol**:
The identifier of an Instrument (e.g. `SAN.MC`, `^GSPC`), and its identity across Tickbase and every app. A rename is a rare manual operation.

**Daily Bar**:
One *finished* session's prices for an Instrument: open, high, low, raw close, adjusted close, volume.
_Avoid_: candle, row

**Quote**:
The latest price of an Instrument, possibly mid-session. It is never stored.
_Avoid_: live price, current price

**FX Rate**:
A currency's daily close against USD.

**Tracked Instrument**:
An Instrument an app asked Tickbase to keep fresh from a given date.

**First load**:
Loading a newly Tracked Instrument's history from its `since`. Until it finishes, the Instrument is *pending*.

**Stale**:
A Tracked Instrument that has received no new Daily Bars for about 10 trading days. The Nightly Run checks it about weekly instead of nightly; its history is never deleted.

**Nightly Run**:
The nightly refresh, around 01:00 UTC from Tuesday to Saturday: one sync job per Tracked Instrument fills the gap up to the last finished session.
_Avoid_: cron, batch

**App**:
A client application of Tickbase, identified by its key.
