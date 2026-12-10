# AES Ohio Energy Usage — Home Assistant App

Logs into your AES Ohio account (`myprofile.aes-ohio.com`), downloads your
electricity usage, and imports correctly-dated hourly totals directly into
Home Assistant's long-term statistics, so the **Energy Dashboard** shows
accurate history.

## How it works

AES Ohio's usage portal turns out to be backed by Opower
(`aeso.opower.com`), reached through a real SAML + OAuth2 federation chain:

```
myprofile.aes-ohio.com (login)
        -> SAML assertion
Oracle Identity Cloud Service (SSO broker)
        -> OAuth2 authorization code
aeso.opower.com (usage data + "Download my data" export)
```

Every hop issues a short-lived, dynamically-generated token, so this app
drives a real headless Chromium (via Playwright) through the whole login
and export flow rather than trying to hand-replicate the redirects. Once on
the usage page, it uses the built-in **Download my data** export (the same
"Green Button" feature available in the portal UI) to get 15-minute
interval usage as CSV, and sums it into hourly totals.

Those hourly totals are imported into Home Assistant via the recorder's
`recorder/import_statistics` WebSocket command as an external statistic.
(`ohio_aes:hourly_usage`) -- Statistics
import lets each hour's usage carry its own real timestamp, so history and
the Energy Dashboard are dated correctly no matter how far behind AES's data
finalization runs.

## Installation

1. In Home Assistant, go to **Settings → Apps → Install App**
2. Click the **⋮** menu → **Repositories**
3. Add this repository URL
4. Find **AES Ohio Energy Usage** and click **Install**

This app requests `homeassistant_api: true`, which lets Supervisor hand it a
scoped token to call Home Assistant's own API. There's nothing to set up
for this yourself; no manual long-lived access token needed.

## Configuration

```yaml
aes_username: "your-aes-ohio-username"
aes_password: "your-aes-ohio-password"
days_back: 3
run_interval_hours: 12
```

`days_back` controls how many days of usage history are requested on each
run (a few days of overlap covers AES's data-finalization lag, and lets the
app re-send and correct recently-finalized hours). Raising it for one run
also backfills older history. `run_interval_hours` controls how often it
logs in and re-checks.

## Home Assistant statistics

Each run imports hourly kWh totals into the external statistic
`ohio_aes:hourly_usage`. To use it:

1. Go to **Settings → Dashboards → Energy**
2. Under "Electricity grid", add a consumption source and select
   **AES Ohio Hourly Usage** (`ohio_aes:hourly_usage`)
3. Optionally, for cost: set **Cost tracking** to **Use an entity tracking
   the total costs** and select **AES Ohio Cost** (`ohio_aes:hourly_cost`)

### Cost tracking

Each run also downloads your bill totals ("Download my data" → "Export all
bill totals") and imports **AES Ohio Cost** (`ohio_aes:hourly_cost`, in USD)
with no setup:

- Each hour's cost is its kWh times the average price of the bill that
  covers it (the bill's total cost divided by its kWh), so rate changes,
  the fixed customer charge, riders, taxes and credits are all included,
  and each billing period adds up to roughly its bill (interval data and
  billed kWh can differ slightly).
- Hours since your latest bill use that bill's average price as an
  estimate. Each run recalculates from the latest bill's start date, so
  they're corrected once the next bill appears.
- The first run computes cost for all the usage already in Home Assistant
  that your bills cover (up to about two years of bills). If your usage
  history has a huge bar (see below), fix that first, or the cost history
  will have a matching one; you can fix the cost statistic the same way.
- **"Use a static price" and "Use an entity with current price" don't work
  with this app.** Home Assistant only offers those for entities, and this
  app imports statistics; a cost statistic is the only cost option the
  Energy Dashboard accepts for them.
- The Energy Dashboard only lists cost statistics in Home Assistant's own
  currency. If yours isn't USD (**Settings → System → General**), the log
  warns and the cost statistic won't be selectable.
- If the bill-totals export fails, the log says so and that run imports
  usage only.

You can also inspect it directly under **Developer Tools → Statistics**.
There's no separate daily statistic. Home Assistant aggregates the hourly
data into daily/monthly views on its own. There is no raw 15-minute-resolution
data either, since HA's statistics tables are hourly-resolution regardless
of import mechanism.

AES's export also reliably pads a several-hour mid-day window every day with
a literal `0.00` kWh reading instead of a real value (for this account,
consistently 9:45am-1:45pm) -- a residential meter doesn't actually draw
zero for hours at a stretch, so this is treated as a reporting placeholder,
not real "no usage" data. Runs of 1+ hour of exact-zero readings, bounded by
real readings on both sides, are estimated instead: a straight-line ramp
between the average of the last 3 real readings before the gap and the
average of the first 3 real readings after it, rather than importing a false
zero-usage dip. Averaging a few readings on each side (rather than just the
one immediately adjacent to the gap) keeps a single noisy interval, e.g.
an AC compressor cycling on right as reporting resumes, from skewing the
whole ramp. This is an estimate, not a measurement. There's no way to flag
it as such once imported, so every fill is logged (at warning level) with
the before/after values it ramped
between. Gaps longer than 6 hours are left alone rather than estimated,
since something that long is more likely a genuine outage than the usual
daily placeholder.

Behind the scenes, each run continues the cumulative running total the
Energy Dashboard needs (statistics `sum` values must always increase, so HA
can compute period consumption as the delta between them) from the total
Home Assistant already has for the hour before the run's window, starting
at 0 on a first import. Re-running the app, including re-sending the
overlapping `days_back` window, is always safe. HA overwrites existing
hours rather than double-counting them, and a revised hour's cumulative
total correctly carries forward through every later hour in that run's
batch. If the app was stopped longer than `days_back`, the log warns about
the gap; raise `days_back` for one run to fill it.

Versions before 0.3.0 kept that running total in
`/share/ohio_aes_state.json` instead. It's no longer used and can be
deleted.

**A huge bar in your Energy Dashboard history?** The first build of
version 0.2.0 (July 15, 2026, fixed the same day) continued each run's
total from the previous run's end while re-sending the overlapping hours,
which left one large jump, about the size of the first run's usage, in the
history of installs that ran it.
Any later reset of the old ledger file could do the same. Those hours are
older than any `days_back` window, so fix them once in **Developer Tools →
Statistics**: find `ohio_aes:hourly_usage`, use its adjust-sum button on
the hour with the jump, and change that hour's value to its real usage.

## Notes

- This app is not affiliated with AES Ohio, Opower, or Oracle.
- Only tested against a single-meter residential account.
