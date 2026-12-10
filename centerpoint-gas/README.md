# CenterPoint Energy Gas Usage — Home Assistant App

Logs into your CenterPoint Energy account, reads your natural gas
billing-history table, and imports each meter-read cycle's usage directly
into Home Assistant's long-term statistics, so the **Energy Dashboard**
shows an accurate gas consumption source.

## How it works

CenterPoint's billing-history page shows a table like this:

```
Reading Date   Meter Reading   CCF   Charges
Jul 06,2026    4851            21    $76.89
Jun 03,2026    4830            20    $76.24
May 05,2026    4810            27    $81.41
```

Unlike a typical interval-usage export, `Meter Reading` here is already the
absolute cumulative total in the same unit as `CCF` (`4783 -> 4830 = 47`
matches two months' combined usage, etc.) -- CenterPoint hands over both the
period value and the running total directly, already in CCF, so each row
can be imported as a fully self-contained statistics entry with no local
cumulative-sum ledger and no unit conversion needed.

(An earlier version incorrectly assumed this column was Therms and applied
an estimated Therms-to-CCF conversion -- confirmed wrong via a live run's
own captured table header, which reads "CCF" directly. See CHANGELOG 0.4.0
if you're upgrading from an affected version.)

Meter-read cycles run roughly every 28-33 days, and the read date itself
floats (observed 3rd-7th of the month on this account), so cycle boundaries
are dated to the real scraped `Reading Date` -- never assumed onto the 1st
of the calendar month.

Since CenterPoint only ever gives us one cumulative reading per cycle, each
cycle's usage is spread evenly across the days between reads (an estimate,
logged as such. There's no real information about how usage actually
varied day to day within a cycle). Each cycle's total still lands exactly
on the real meter-read date, so weekly/monthly Energy Dashboard views
(which just sum whatever's in range) are accurate either way. This only
changes what the *daily* view looks like, turning one big spike every ~30
days into a continuous (flat, within each cycle) daily usage line. The
oldest available row has no prior reading to anchor a cycle length
against, so it's imported as a single-day entry on its own reading date
instead.

**Monthly bars won't match the billing table row for row.** A row's
`Reading Date` ends its cycle, so a "Dec 03" row (say 32 CCF from Oct 30)
is mostly November usage: the Energy Dashboard shows about 3 days of it in
December and the rest in November. Totals over the same dates do match.

### Login and 2FA

CenterPoint's login can challenge with a verification code, though not on
every login -- the site remembers the device for a while, and successful
runs keep extending that trust window (see below). The full flow, confirmed
end-to-end against live runs:

1. The app persists the browser session (cookies) to
   `/data/centerpoint_state.json` after every successful login. Most runs
   reuse that session and skip login/2FA entirely.
2. If a fresh login is needed, an intermediate "Multi-factor Authentication"
   page asks whether to send the code via **Phone** (pre-selected by
   default) or **Email**. The app selects Email (Phone isn't an option
   here, since only Gmail-based retrieval is implemented).
3. The page that follows doesn't send anything until a separate **Send
   Code** button is clicked -- the app clicks it, waits for the code field
   to become enabled, then reads the verification code directly from a
   Gmail inbox via IMAP, using an app password -- **but only if
   `gmail_address`/`gmail_app_password` are configured.** Both are
   optional; if 2FA is ever challenged with these left blank, the run fails
   with a clear log message telling you to either configure them or log
   into CenterPoint manually once to refresh the remembered-device session,
   rather than crashing confusingly.
4. The code is submitted and the app waits for the login domain to
   actually be left before continuing, since that final verification step
   is asynchronous too. That's also the point at which the code counts as
   "used", so if `delete_2fa_email` is on, the email is trashed here and
   not a moment earlier.

**Security note:** the Gmail app password grants IMAP read access to the
*entire* mailbox, not just CenterPoint's emails -- there's no way to scope an
app password more narrowly than that. If you'd rather not grant that to your
everyday inbox, a dedicated Gmail account used only for utility/2FA mail is
a stronger isolation option, though that's up to you. If 2FA rarely
triggers for your account, leaving these blank until/unless it actually
happens is a completely reasonable choice.

## Installation

1. In Home Assistant, go to **Settings → Apps → Install App**
2. Click the **⋮** menu → **Repositories**
3. Add this repository URL
4. Find **CenterPoint Energy Gas Usage** and click **Install**

This app requests `homeassistant_api: true`, which lets Supervisor hand it a
scoped token to call Home Assistant's own API -- no manual long-lived access
token needed.

## Configuration

```yaml
centerpoint_username: "your-centerpoint-username"
centerpoint_password: "your-centerpoint-password"
gmail_address: ""
gmail_app_password: ""
delete_2fa_email: false
cycles_back: 3
run_interval_hours: 24
cost_include_basic_charge: true
```

- No meter number or installation ID to configure -- the app lands on the
  account home page and clicks through to usage history the way a real user
  would, rather than needing those account-specific identifiers itself.
- `centerpoint_username`/`centerpoint_password` can be an **Authorized
  User** login instead of the account holder's own: create it from My
  Account's **Authorized Users** page with view access to the gas account.
  That keeps your everyday CenterPoint login out of Home Assistant, and any
  2FA codes go to the Authorized User's email (for example a Gmail account
  dedicated to this app). An Authorized User lands on a page with no account
  selected, so the app opens the account summary itself and remembers it in
  `/data/centerpoint_account_url.txt`. If the login can see more than one
  account, it uses the first one listed.
- `gmail_address`/`gmail_app_password` are optional -- only needed for
  automatic 2FA-code recovery, which hasn't been observed to trigger yet.
  Leave both blank until/unless you actually see a 2FA-related failure in
  the log. `gmail_app_password` requires 2-Step Verification enabled on the
  Google account to generate (Google Account → Security → App passwords).
- `delete_2fa_email` (default `false`) moves each verification-code email to
  Gmail's Trash once its code has actually been accepted and the login has
  gone through -- never before that, so if a submission fails the email is
  still there to re-read. It's trashed rather than permanently erased, so
  Google's usual 30-day Trash retention applies and an unwanted delete is
  recoverable. Only relevant when `gmail_address`/`gmail_app_password` are
  set and 2FA actually gets challenged; a delete that fails is logged as a
  warning and never fails the run. Note that enabling this means the app
  needs IMAP *write* access to the mailbox, not just read -- the same app
  password already grants both, but it's the difference between the app
  only being able to look at your mail and being able to modify it.
- `cycles_back` controls how many recent meter-read cycles are (re-)imported
  each run (as daily-spread entries, not one entry per cycle -- see below).
  The billing-history table shows at most 24 rows and doesn't paginate, so
  anything higher just imports everything available.
- `cost_include_basic_charge` controls whether the **CenterPoint Gas
  Cost** statistic includes the fixed monthly basic charge (see "Cost
  tracking" below). On by default, so cost matches your bill.
- `run_interval_hours` defaults much higher than a typical usage add-on --
  a new row only ever appears once per meter-read cycle (roughly every
  28-33 days), so frequent runs just risk unnecessary logins for no new data.

## Standalone Home Assistant Core usage (no Supervisor)

If you run Home Assistant Core directly (no Supervisor/HAOS -- e.g. a venv
or a plain Docker container without the add-on framework), `core.py` lets
you run this same collector against your Core instance's regular API
instead of installing it as a Supervisor add-on.

### Docker image

If your Home Assistant runs in plain Docker, the easiest route is the
prebuilt image -- no need to clone this repo:

```
ghcr.io/adamjthompson/centerpoint-gas:latest
```

It's multi-arch (amd64 and arm64), so the same tag works on a PC/NAS or a
Raspberry Pi. Pin a version tag (e.g. `:0.4.13`, matching this app's
version in `config.yaml`) instead of `:latest` if you'd rather upgrade on
your own schedule.

**docker-compose:**

```yaml
services:
  centerpoint-gas:
    image: ghcr.io/adamjthompson/centerpoint-gas:latest
    container_name: centerpoint-gas
    restart: unless-stopped
    environment:
      HA_URL: "http://192.168.1.10:8123"
      HA_TOKEN: "your-long-lived-access-token"
      CENTERPOINT_USERNAME: "your-centerpoint-username"
      CENTERPOINT_PASSWORD: "your-centerpoint-password"
      GMAIL_ADDRESS: ""
      GMAIL_APP_PASSWORD: ""
      DELETE_2FA_EMAIL: "false"
      CYCLES_BACK: "3"
      RUN_INTERVAL_HOURS: "24"
    volumes:
      - ./centerpoint-gas-data:/data
```

**docker run:**

```bash
docker run -d --name centerpoint-gas --restart unless-stopped \
  -e HA_URL="http://192.168.1.10:8123" \
  -e HA_TOKEN="your-long-lived-access-token" \
  -e CENTERPOINT_USERNAME="your-centerpoint-username" \
  -e CENTERPOINT_PASSWORD="your-centerpoint-password" \
  -v "$PWD/centerpoint-gas-data:/data" \
  ghcr.io/adamjthompson/centerpoint-gas:latest
```

| Variable | Required | Default | Notes |
|---|---|---|---|
| `HA_URL` | yes | | Base URL of Home Assistant, as reachable *from this container* (see below) |
| `HA_TOKEN` | yes | | Long-lived access token (**Profile → Security → Long-Lived Access Tokens**) |
| `CENTERPOINT_USERNAME` | yes | | |
| `CENTERPOINT_PASSWORD` | yes | | |
| `GMAIL_ADDRESS` | no | | For reading the 2FA code; see "Login and 2FA" |
| `GMAIL_APP_PASSWORD` | no | | |
| `DELETE_2FA_EMAIL` | no | `false` | Literal `true` to enable |
| `CYCLES_BACK` | no | `3` | 1-24 |
| `RUN_INTERVAL_HOURS` | no | `24` | 1-168; the container runs once at start, then on this interval |
| `COST_INCLUDE_BASIC_CHARGE` | no | `true` | `false` leaves the monthly basic charge out of the cost statistic |

Notes:

- **`HA_URL` must be reachable from inside the container.** If Home
  Assistant uses `network_mode: host` (the usual setup), use the host's LAN
  IP, e.g. `http://192.168.1.10:8123`. `localhost` won't work, because it
  refers to the CenterPoint container itself. If both containers share a
  Docker network, you can use the HA service name, e.g.
  `http://homeassistant:8123`.
- **Mount `/data`.** The saved CenterPoint login session lives there.
  Without a volume it's lost whenever the container is recreated, and every
  run starts with a fresh login, which is much more likely to trigger 2FA.
- **Configure Gmail for a new container.** A brand-new container has no
  saved session, so the first login may well ask for a verification code.
  Without `GMAIL_ADDRESS`/`GMAIL_APP_PASSWORD` that run fails and there's
  no way to enter the code by hand.
- To keep credentials out of your compose file, put the variables in an
  `.env`-style file and use `env_file:` instead of `environment:`.
- Missing or invalid settings stop the container right away with an error
  in `docker logs centerpoint-gas`.
- The image is a few hundred MB, mostly Chromium.

### Running `core.py` directly

Without Docker, you can run the collector from a clone of this repo
(Python 3, `pip install -r requirements.txt`, and a system Chromium; set
`CHROMIUM_PATH` if it isn't at `/usr/bin/chromium-browser`):

```bash
export CENTERPOINT_USERNAME="your-centerpoint-username"
export CENTERPOINT_PASSWORD="your-centerpoint-password"
export HA_URL="http://homeassistant.local:8123"
export HA_TOKEN="your-long-lived-access-token"
python3 centerpoint-gas/core.py
```

- `HA_URL` is your Home Assistant Core instance's base URL.
- `HA_TOKEN` is a long-lived access token (**Profile → Security →
  Long-Lived Access Tokens** in Home Assistant), since there's no Supervisor
  to inject one automatically.
- Every other config option (`gmail_address`, `gmail_app_password`,
  `delete_2fa_email`, `cycles_back`) is set the same way as the Supervisor
  add-on -- as an environment variable, using the same names (uppercased).
  `DELETE_2FA_EMAIL` is read as the literal string `true`; anything else,
  including unset, leaves it off.
- Run it on a schedule yourself (cron, systemd timer, etc.) -- `core.py`
  runs once and exits (the Docker image's `standalone.sh` and the add-on's
  `run.sh` provide the loop), so `RUN_INTERVAL_HOURS` doesn't apply here.
- The session file is written to `/data/centerpoint_state.json`, so that
  directory must exist and be writable.

`core.py` works by pointing the same collector at your Core instance's
`/api` and `/api/websocket` endpoints instead of the Supervisor-proxied
ones. It relies on `centerpoint-gas.py` exposing `SUPERVISOR_TOKEN`/
`SUPERVISOR_API_BASE`/`SUPERVISOR_WS_URL` as simple module-level values --
if that internal structure changes in a future update, `core.py` may need
a matching update.

## Home Assistant statistics

Each run imports gas usage into the external statistic
`centerpoint_gas:cycle_usage_ccf` (in real, metered CCF -- see "How it
works" above). To use it:

1. Go to **Settings → Dashboards → Energy**
2. Under "Gas consumption", add a source and select
   **CenterPoint Gas Usage (CCF)** (`centerpoint_gas:cycle_usage_ccf`)
3. Optionally, for cost: set **Cost tracking** to **Use an entity tracking
   the total costs** and select **CenterPoint Gas Cost**
   (`centerpoint_gas:billed_cost`)

### Cost tracking

Each run also imports **CenterPoint Gas Cost** (`centerpoint_gas:billed_cost`,
in USD) from the billing table's **Charges** column: what CenterPoint
actually billed for each cycle, spread across the cycle's days the same way
usage is. Because it's the real bill, rate changes (CenterPoint's gas cost
changes month to month), taxes and fees are all included, with no price to
configure. Monthly cost bars follow the same calendar-month split as usage,
so they won't match individual bills, but totals over the same dates do.

- **"Use a static price" and "Use an entity with current price" don't work
  with this app.** Home Assistant only offers those for entities, and this
  app imports statistics; a cost statistic is the only cost option the
  Energy Dashboard accepts for them.
- Charges include the fixed monthly **Basic Charges**. Set
  `cost_include_basic_charge` (`COST_INCLUDE_BASIC_CHARGE` for Docker) to
  off/`false` to track only the usage-based part of each bill.
- The Energy Dashboard only lists cost statistics in Home Assistant's own
  currency. If yours isn't USD (**Settings → System → General**), the log
  warns and the cost statistic won't be selectable.
- Cost history covers the same `cycles_back` window as usage. Raise it for
  one run to import older bills.

Each run continues the running total Home Assistant already has for this
statistic (starting from 0 on the very first import), computed from the
real meter readings, so re-running with any `cycles_back` value is safe --
HA overwrites existing entries by date rather than duplicating them. If the
container or app was stopped long enough that its last import is older
than the `cycles_back` window, the log warns about the gap; raise
`cycles_back` for one run to fill it.

**If you installed a version before 0.4.16** and the Energy Dashboard shows
one huge bar (roughly your whole meter reading, e.g. 1,300+ CCF) in the
month of your first import, that's a bug those versions had: they stored
the absolute meter reading, and Home Assistant counts the first value in
full. If your first import is inside the current `cycles_back` window
(e.g. you installed within the last 3 cycles), the next run fixes it by
itself. Otherwise, fix it once in **Developer Tools → Statistics**: find
`centerpoint_gas:cycle_usage_ccf`, use its adjust-sum button on the first
imported hour, and change that hour's value to its real usage (the first
day's share of that cycle, or 0). **If you installed a
version before 0.4.0**, the cycles it already imported were inflated by
~3.7% (see CHANGELOG 0.4.0) -- temporarily raise `cycles_back` once to
re-cover and overwrite them with correct values.

## First-run debugging

**The full pipeline is confirmed working end-to-end against the live
site**, including a fresh login through the entire 2FA flow (method
choice, Send Code, email retrieval, code verification) and a reused
remembered-device session on a later run. The 2FA email itself is
confirmed against a real captured message: sent by
`msonlineservicesteam@microsoftonline.com` (Microsoft's own Azure B2C
verification-email service, not a centerpointenergy.com address) with
subject "CenterPoint Energy account email verification code" and a 6-digit
code in the body.

If a run fails, check the log. `_navigate_to_billing_history` and
`scrape_billing_history` both log the actual page text/links on failure
(not saved to a file, just to the container log) specifically so a failure
here is diagnosable without needing a screenshot.

## Notes

- This app is not affiliated with CenterPoint Energy or Google.
- Only tested against a single-meter residential account. The full
  pipeline -- login, the full 2FA flow, navigation, scrape, and statistics
  import -- is confirmed working end-to-end against the live site.
