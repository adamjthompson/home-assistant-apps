#!/usr/bin/env python3
"""
AES Ohio Energy Usage
Logs into myprofile.aes-ohio.com, follows the SAML/OIDC handoff to AES's
Opower-hosted usage portal (aeso.opower.com), downloads the interval usage
export, and imports the latest hourly totals into Home Assistant's long-term
statistics as an external statistic, so the Energy Dashboard shows correctly
-dated history (a plain sensor state can't be backdated -- HA timestamps
state changes at message-arrival time, not by any embedded date/time).

Login itself is a three-domain federation (AES Ohio ASP.NET WebForms ->
Oracle Identity Cloud Service SAML/OAuth -> Opower), so a real browser
(Playwright) drives it rather than hand-replicating every redirect.
"""

import asyncio
import contextlib
import csv
import logging
import os
import re
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ohio_aes")

# ─── Configuration ────────────────────────────────────────────────────────────

AES_USERNAME = os.environ["AES_USERNAME"]
AES_PASSWORD = os.environ["AES_PASSWORD"]
DAYS_BACK = int(os.environ.get("DAYS_BACK", 3))

CHROMIUM_PATH = os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium-browser")
DOWNLOAD_PATH = "/tmp/ohio_aes_export.zip"
# Zip or plain CSV, whichever Opower sends (parse_bill_totals handles both).
BILLS_PATH = "/tmp/ohio_aes_bills"

LOGIN_URL = "https://myprofile.aes-ohio.com/Profile/Login.aspx"

# `homeassistant_api: true` in config.yaml makes Supervisor inject this token
# and proxy these two hosts to HA Core -- no manual long-lived token needed.
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
SUPERVISOR_API_BASE = "http://supervisor/core/api"
SUPERVISOR_WS_URL = "ws://supervisor/core/websocket"

# "external" statistic (colon-separated, not a real entity/integration domain)
# -- this is what gets added as an Energy Dashboard grid-consumption source.
STATISTIC_ID = "ohio_aes:hourly_usage"
COST_STATISTIC_ID = "ohio_aes:hourly_cost"
# HA's Energy Dashboard only offers a cost statistic whose unit is HA's own
# configured currency code; AES Ohio bills in US dollars.
COST_CURRENCY = "USD"


# ─── Browser automation ───────────────────────────────────────────────────────

async def download_usage_export():
    # Every wait below uses "load", not "networkidle" -- confirmed via a
    # real run that networkidle can hang past its own timeout on
    # real-world sites with persistent background network activity
    # (analytics, heartbeats, etc.), even once the page itself has
    # genuinely finished loading. "load" is a much more reliable signal
    # that a page is actually usable (same fix applied to centerpoint-gas
    # after it hit the identical failure mode).
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=CHROMIUM_PATH,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(accept_downloads=True)
        page = await context.new_page()

        try:
            log.info("Logging into myprofile.aes-ohio.com")
            await page.goto(LOGIN_URL, wait_until="load")
            await page.fill('input[name="ctl00$MainContent$LoginControl$UserName"]', AES_USERNAME)
            await page.fill('input[name="ctl00$MainContent$LoginControl$Password"]', AES_PASSWORD)
            await page.click('input[name="ctl00$MainContent$LoginControl$btnLogin"]')
            await page.wait_for_load_state("load")

            # "PowerView" (the "My Usage" dropdown's link to Opower) opens in a new
            # tab via the SAML handoff (AES -> Oracle IDCS -> Opower). Its dropdown
            # is CSS hover-only and closes mid-click before Playwright could reach
            # it, so rather than fight that we open the known target URL directly
            # in a new tab in the same (already-authenticated) browser context.
            log.info("Navigating to Your Energy Use")
            page = await context.new_page()
            await page.goto("http://aeso.opower.com/ei/x/dashboard", wait_until="load")
            await page.wait_for_url(re.compile(r"aeso\.opower\.com"), timeout=45_000)

            # "Download my data" lives on the energy-use-details page, not the
            # dashboard -- the dashboard goto above only establishes the
            # authenticated Opower session.
            log.info("Navigating to Energy Use Details")
            await page.goto("https://aeso.opower.com/ei/x/energy-use-details/", wait_until="load")

            log.info("Opening 'Download my data'")
            await page.get_by_text("Download my data", exact=False).click()
            await page.get_by_text("Export usage for a range of days", exact=False).click()

            end_date = datetime.now().date() - timedelta(days=1)
            start_date = end_date - timedelta(days=DAYS_BACK - 1)
            # get_by_label("From"/"To") is ambiguous here: these inputs' aria-label
            # ("select-date-to - Enter end date...") overrides the wrapping "To"
            # label text for accessible-name purposes, and "To" also substring-
            # matches unrelated elements (e.g. "Scroll to next bill range").
            await page.locator("#date-selector--select-date-from").fill(start_date.strftime("%m/%d/%Y"))
            await page.locator("#date-selector--select-date-to").fill(end_date.strftime("%m/%d/%Y"))
            await page.get_by_text("CSV", exact=True).click()

            log.info("Requesting export for %s to %s", start_date, end_date)
            async with page.expect_download(timeout=120_000) as download_info:
                await page.get_by_role("button", name="Export").click()
            download = await download_info.value
            await download.save_as(DOWNLOAD_PATH)

            bills_path = await _download_bill_totals(page)

        except Exception:
            log.exception("Automation failed")
            raise
        finally:
            await browser.close()

    return DOWNLOAD_PATH, bills_path


async def _download_bill_totals(page):
    """Export every bill's period, kWh and total cost, for the cost statistic.

    Confirmed by hand on the live site: "Download my data" -> "Export all
    bill totals" -> CSV gives TYPE / START DATE / END DATE / USAGE (kWh) /
    COST / NOTES, one row per bill. Not yet confirmed from this automation,
    so it's best effort: a failure here is logged and only skips the cost
    statistic for this run -- the usage export above has already succeeded.
    """
    try:
        log.info("Exporting bill totals")
        bill_option = page.get_by_text("Export all bill totals", exact=False).first
        # The dialog may have closed after the usage export, or still be open.
        if not await bill_option.is_visible():
            await page.get_by_text("Download my data", exact=False).click()
        await bill_option.click()
        csv_option = page.get_by_text("CSV", exact=True)
        if await csv_option.count() > 0 and await csv_option.first.is_visible():
            await csv_option.first.click()
        async with page.expect_download(timeout=120_000) as download_info:
            await page.get_by_role("button", name="Export").click()
        download = await download_info.value
        await download.save_as(BILLS_PATH)
        return BILLS_PATH
    except Exception:
        log.warning(
            "Could not export bill totals -- skipping the cost statistic this run",
            exc_info=True,
        )
        return None


# ─── CSV parsing ───────────────────────────────────────────────────────────────

# The export's DATE column format has been observed as both "7/11/26" and
# "2026-07-13" across runs -- likely a locale difference between the
# container's headless Chromium and a regular browser -- so parsing is
# defensive against either rather than assuming one.
_EXPORT_DATE_FORMATS = ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d")


def _parse_export_date(date_str):
    for fmt in _EXPORT_DATE_FORMATS:
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized export DATE format: {date_str!r}")


_INTERVAL_MINUTES = 15
_INTERVAL_STEP = timedelta(minutes=_INTERVAL_MINUTES)

# AES/Opower's export reliably pads several consecutive 15-minute rows
# mid-day (observed daily, exactly 9:45am-1:45pm) with a literal 0.00 kWh
# instead of omitting them or reporting a real reading -- a residential meter
# doesn't actually draw zero for a 4-hour stretch every single day regardless
# of weekday/weekend, and 0.00 doesn't appear anywhere else in the export, so
# this reads as a reporting placeholder rather than real "no usage" data.
# Runs of at least this many consecutive exact-zero readings, bounded by real
# (nonzero) readings on both sides, are treated as missing rather than
# genuine zero usage.
_SUSPECT_ZERO_RUN = 4

# Rather than import a gap (missing or zero-padded rows) as a false
# zero-usage dip, a gap fully bounded by real readings on both sides is
# filled with an estimate -- but only up to this long; anything longer is far
# more likely a genuine outage (meter down, account inactive, add-on off for
# a while) than the same daily reporting hole, and silently fabricating hours
# of history for that would be worse than leaving it missing.
_MAX_FILLABLE_GAP = timedelta(hours=6)


def _strip_suspect_zero_runs(readings):
    """Un-fill runs of exact-zero readings that look like a reporting
    placeholder rather than real zero usage, so _fill_interval_gaps below
    estimates them instead of importing a false zero-usage dip.
    """
    ordered = sorted(readings)
    stripped = dict(readings)

    run_start = None
    for i, ts in enumerate(ordered):
        if readings[ts] == 0.0:
            if run_start is None:
                run_start = i
            continue
        if run_start is not None and run_start > 0 and i - run_start >= _SUSPECT_ZERO_RUN:
            for j in range(run_start, i):
                del stripped[ordered[j]]
        run_start = None

    return stripped


# A single 15-minute reading is noisy (e.g. an AC compressor cycling on can
# make one interval read 2-3x its neighbors), so anchoring a ramp to just the
# one reading immediately adjacent to a gap risks that one spike skewing the
# whole ramp. Averaging a few real readings on each side instead gives a
# steadier endpoint.
_ANCHOR_WINDOW = 3


def _fill_interval_gaps(readings):
    """Estimate missing 15-minute readings strictly between two known ones.

    Each missing run is linearly interpolated between the average of the
    last few real readings before the gap and the average of the first few
    real readings after it -- these are estimates, not measurements, and
    HA's import_statistics has no way to flag them as such, so every fill is
    logged here for anyone auditing the add-on's logs.
    """
    if len(readings) < 2:
        return readings

    filled = dict(readings)
    ordered = sorted(readings)

    for idx in range(len(ordered) - 1):
        before, after = ordered[idx], ordered[idx + 1]
        gap = after - before
        missing_steps = round(gap / _INTERVAL_STEP) - 1
        if missing_steps <= 0:
            continue

        if gap > _MAX_FILLABLE_GAP:
            log.warning(
                "Leaving a %s gap between %s and %s unfilled -- longer than the "
                "%s ceiling for estimated data, likely a real outage rather than "
                "the usual daily reporting hole",
                gap, before, after, _MAX_FILLABLE_GAP,
            )
            continue

        before_window = ordered[max(0, idx - _ANCHOR_WINDOW + 1):idx + 1]
        after_window = ordered[idx + 1:idx + 1 + _ANCHOR_WINDOW]
        before_usage = sum(readings[ts] for ts in before_window) / len(before_window)
        after_usage = sum(readings[ts] for ts in after_window) / len(after_window)
        log.warning(
            "Estimating %d missing 15-minute reading(s) between %s and %s "
            "(ramp from %.3f to %.3f kWh, each averaged over %d neighboring "
            "reading(s) -- not measured data)",
            missing_steps, before, after, before_usage, after_usage, _ANCHOR_WINDOW,
        )
        for i in range(1, missing_steps + 1):
            t = i / (missing_steps + 1)
            filled[before + _INTERVAL_STEP * i] = round(
                before_usage + (after_usage - before_usage) * t, 3
            )

    return filled


def parse_hourly_totals(zip_path):
    with zipfile.ZipFile(zip_path) as z:
        csv_name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        raw = z.read(csv_name).decode("utf-8-sig")

    # The export has a few "Name,/Address,/Account Number," metadata lines
    # before the real interval table -- find the actual header row.
    lines = raw.splitlines()
    header_idx = next(i for i, line in enumerate(lines) if line.startswith("TYPE,DATE"))
    reader = csv.DictReader(lines[header_idx:])
    # Logged so it's visible whether this account's export carries anything
    # beyond usage (e.g. a COST column) -- not confirmed for AES Ohio.
    log.info("Export columns: %s", reader.fieldnames)

    readings = {}
    for row in reader:
        if row.get("TYPE") != "Electric usage":
            continue
        start_time = row.get("START TIME")
        if not start_time:
            continue
        date = _parse_export_date(row["DATE"])
        hour, minute = (int(p) for p in start_time.split(":")[:2])
        timestamp = datetime.combine(date, datetime.min.time()) + timedelta(hours=hour, minutes=minute)
        usage = float(row["USAGE (kWh)"] or 0)
        readings[timestamp] = readings.get(timestamp, 0.0) + usage

    readings = _fill_interval_gaps(_strip_suspect_zero_runs(readings))

    hourly_totals = {}
    for timestamp, usage in readings.items():
        bucket = timestamp.replace(minute=0, second=0, microsecond=0).isoformat()
        hourly_totals[bucket] = hourly_totals.get(bucket, 0.0) + usage

    return hourly_totals


def _parse_money(text):
    """'$198.51 ' -> 198.51; '($5.00)' or '-$5.00' -> -5.0; None if empty."""
    if text is None:
        return None
    cleaned = text.strip()
    negative = cleaned.startswith("(") or cleaned.startswith("-")
    cleaned = cleaned.strip("()-").replace("$", "").replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return -value if negative else value


def parse_bill_totals(path):
    """[{start, end, kwh, cost}] from the bill-totals export, oldest first.

    `start` and `end` are inclusive dates: consecutive bills run e.g.
    9/17/24-10/16/24, then 10/17/24-11/12/24.
    """
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            csv_name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            raw = z.read(csv_name).decode("utf-8-sig")
    else:
        with open(path, encoding="utf-8-sig") as f:
            raw = f.read()

    lines = raw.splitlines()
    header_idx = next(i for i, line in enumerate(lines) if line.startswith("TYPE,START DATE"))
    bills = []
    for row in csv.DictReader(lines[header_idx:]):
        if not (row.get("TYPE") or "").endswith("billing"):
            continue
        try:
            bill = {
                "start": _parse_export_date(row["START DATE"].strip()),
                "end": _parse_export_date(row["END DATE"].strip()),
                "kwh": float(row["USAGE (kWh)"].replace(",", "")),
                "cost": _parse_money(row["COST"]),
            }
        except (KeyError, ValueError, AttributeError):
            log.warning("Skipping unreadable bill row: %r", row)
            continue
        if bill["cost"] is None or bill["kwh"] <= 0:
            log.warning("Skipping bill row without usable kWh/cost: %r", row)
            continue
        bills.append(bill)
    return sorted(bills, key=lambda b: b["start"])


# ─── Statistics import ─────────────────────────────────────────────────────────
#
# HA's `recorder/import_statistics` is WebSocket-only (there is no REST
# service for it), and requires `sum` to be a monotonically increasing
# cumulative running total -- not the discrete per-hour kWh amount -- since
# the Energy Dashboard computes displayed consumption as the delta between
# consecutive `sum` values.
#
# Each run builds its window's sums from 0 and then continues them from the
# total HA already holds for the hour before the window (see
# _last_sum_before / _rebase_sums). Earlier versions kept that running total
# in a ledger file (/share/ohio_aes_state.json) instead; HA's own statistic
# is the same number, but can't drift from what's actually imported -- a
# lost or reset ledger restarted the total at 0 under existing history,
# which shows as a huge jump. It also makes a larger `days_back` safe: the
# newly exposed hours continue from whatever HA has before them.
# Re-submitting an hour that already exists safely overwrites it, so
# resubmitting this run's whole overlap window is self-correcting if AES
# revises a recent hour's value.

def _localize(hour, tz):
    return datetime.fromisoformat(hour).replace(tzinfo=tz)


def compute_statistics_entries(hourly_totals, tz):
    """Hourly usage entries, with `sum` starting at 0 before the first hour."""
    entries = []
    running = 0.0
    for hour in sorted(hourly_totals):
        running += hourly_totals[hour]
        entries.append({
            "start": _localize(hour, tz).isoformat(),
            "state": round(hourly_totals[hour], 3),
            "sum": round(running, 3),
        })
    return entries


async def get_ha_config():
    headers = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{SUPERVISOR_API_BASE}/config", headers=headers) as resp:
            resp.raise_for_status()
            return await resp.json()


def _stat_start_to_datetime(value):
    # HA returns `start` as epoch milliseconds (2023.3+) or an ISO string.
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    return datetime.fromisoformat(value)


class _HAWebSocket:
    """An authenticated HA WebSocket connection with incrementing message ids."""

    def __init__(self, ws):
        self._ws = ws
        self._next_id = 1

    async def call(self, payload):
        msg_id = self._next_id
        self._next_id += 1
        await self._ws.send_json({"id": msg_id, **payload})
        while True:
            result = await self._ws.receive_json()
            if result.get("id") == msg_id and result.get("type") == "result":
                break
        if not result.get("success"):
            raise RuntimeError(f"{payload.get('type')} failed: {result}")
        return result.get("result")


@contextlib.asynccontextmanager
async def _ha_websocket():
    headers = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(SUPERVISOR_WS_URL, headers=headers) as ws:
            auth_required = await ws.receive_json()
            if auth_required.get("type") != "auth_required":
                raise RuntimeError(f"Unexpected HA WebSocket handshake message: {auth_required}")

            await ws.send_json({"type": "auth", "access_token": SUPERVISOR_TOKEN})
            auth_result = await ws.receive_json()
            if auth_result.get("type") != "auth_ok":
                raise RuntimeError(f"HA WebSocket auth failed: {auth_result}")
            yield _HAWebSocket(ws)


async def _query_sums(ha, statistic_id, period, start, end):
    result = await ha.call({
        "type": "recorder/statistics_during_period",
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "statistic_ids": [statistic_id],
        "period": period,
        "types": ["sum"],
    })
    rows = [r for r in (result or {}).get(statistic_id, []) if r.get("sum") is not None]
    return sorted(
        ((_stat_start_to_datetime(r["start"]), float(r["sum"])) for r in rows),
        key=lambda pair: pair[0],
    )


async def _last_sum_before(ha, statistic_id, before):
    """The (start, sum) of the statistic's last hour starting before
    `before`, or None if there isn't one.

    Normally that's the hour right before this run's window, found in a
    short hourly query. After a longer gap, a daily query over up to ~2
    years finds the last day with data (cheap, unlike hourly rows over the
    same span), then an hourly query within that day finds its last hour.
    """
    rows = await _query_sums(ha, statistic_id, "hour", before - timedelta(days=3), before)
    if rows:
        return rows[-1]
    days = await _query_sums(ha, statistic_id, "day", before - timedelta(days=800), before)
    if not days:
        return None
    day_start, day_sum = days[-1]
    rows = await _query_sums(ha, statistic_id, "hour", day_start, min(day_start + timedelta(days=1), before))
    return rows[-1] if rows else (day_start, day_sum)


def _rebase_sums(entries, statistic_id, prior):
    """Continue the entries' sums (which start at 0) from the statistic's
    existing running total, or leave them starting at 0 if there is none."""
    first_start = datetime.fromisoformat(entries[0]["start"])
    if prior is None:
        log.info(
            "No earlier %s statistics in Home Assistant -- starting the "
            "running total at 0 from %s", statistic_id, first_start,
        )
        return
    prior_start, prior_sum = prior
    # In UTC: same-zone datetime arithmetic is wall-clock arithmetic, which
    # would be an hour off across a DST change.
    expected = first_start.astimezone(timezone.utc) - timedelta(hours=1)
    if prior_start != expected:
        log.warning(
            "The last existing %s entry is from %s, not the hour before this "
            "run's first hour (%s) -- the hours in between won't show in Home "
            "Assistant. Raise days_back for one run to cover that gap.",
            statistic_id, prior_start.astimezone(first_start.tzinfo), first_start,
        )
    for entry in entries:
        entry["sum"] = round(entry["sum"] + prior_sum, 4)


async def import_statistic(ha, metadata, entries):
    if not entries:
        return
    first_start = datetime.fromisoformat(entries[0]["start"])
    prior = await _last_sum_before(ha, metadata["statistic_id"], first_start)
    _rebase_sums(entries, metadata["statistic_id"], prior)
    await ha.call({
        "type": "recorder/import_statistics",
        "metadata": {"has_sum": True, "source": "ohio_aes", "mean_type": 0, **metadata},
        "stats": entries,
    })
    log.info(
        "Imported %d %s entries (%s .. %s)",
        len(entries), metadata["statistic_id"], entries[0]["start"], entries[-1]["start"],
    )


def _bill_rate_for(day, bills):
    """$/kWh for a local date: the average price of the bill covering it,
    the latest bill's for days after it (an estimate until the next bill),
    or None before the first bill."""
    for bill in bills:
        if bill["start"] <= day <= bill["end"]:
            return bill["cost"] / bill["kwh"]
    if day > bills[-1]["end"]:
        return bills[-1]["cost"] / bills[-1]["kwh"]
    return None


async def import_bill_cost(ha, bills, tz):
    """Import the cost statistic: each hour's kWh (from the usage statistic
    already in HA) times its bill's average price.

    The average price is the bill's total cost divided by its kWh, so rate
    changes, fixed charges, riders, taxes and credits are all included, and
    a billing period's hours add up to that bill (give or take differences
    between interval data and billed kWh). Hours since the latest bill use
    its price as an estimate; every run recomputes from the latest bill's
    start, so they're corrected once the next bill appears. A first run
    (no cost statistic yet) computes cost for all usage the bills cover.
    """
    cost_start = datetime.combine(bills[-1]["start"], datetime.min.time()).replace(tzinfo=tz)
    prior = await _last_sum_before(ha, COST_STATISTIC_ID, cost_start)
    if prior is None:
        cost_start = datetime.combine(bills[0]["start"], datetime.min.time()).replace(tzinfo=tz)
        log.info("No earlier %s statistics -- computing cost back to the first bill (%s)",
                 COST_STATISTIC_ID, bills[0]["start"])

    # Hourly usage is the difference between consecutive usage sums. The
    # baseline is the last usage sum before cost_start, even across a gap
    # (0 if the usage statistic starts inside this range, since its running
    # total starts at 0).
    usage_prior = await _last_sum_before(ha, STATISTIC_ID, cost_start)
    prev_sum = usage_prior[1] if usage_prior else 0.0
    rows = await _query_sums(
        ha, STATISTIC_ID, "hour", cost_start, datetime.now(timezone.utc) + timedelta(days=1),
    )
    entries = []
    running = 0.0
    for start, usage_sum in rows:
        kwh = usage_sum - prev_sum
        prev_sum = usage_sum
        rate = _bill_rate_for(start.astimezone(tz).date(), bills)
        if rate is None:
            continue
        # Rounded before summing, so a re-run that continues from a stored
        # (rounded) total reproduces exactly the same sums.
        cost = round(kwh * rate, 4)
        running += cost
        entries.append({
            "start": start.astimezone(tz).isoformat(),
            "state": cost,
            "sum": round(running, 4),
        })
    if not entries:
        log.info("No usage in Home Assistant covered by a bill yet -- no cost to import")
        return
    _rebase_sums(entries, COST_STATISTIC_ID, prior)
    await ha.call({
        "type": "recorder/import_statistics",
        "metadata": {"has_sum": True, "source": "ohio_aes", "mean_type": 0, **COST_METADATA},
        "stats": entries,
    })
    log.info(
        "Imported %d %s entries (%s .. %s; latest bill %s-%s at $%.4f/kWh)",
        len(entries), COST_STATISTIC_ID, entries[0]["start"], entries[-1]["start"],
        bills[-1]["start"], bills[-1]["end"], bills[-1]["cost"] / bills[-1]["kwh"],
    )


USAGE_METADATA = {
    "statistic_id": STATISTIC_ID,
    "name": "AES Ohio Hourly Usage",
    "unit_of_measurement": "kWh",
    "unit_class": "energy",
}
COST_METADATA = {
    "statistic_id": COST_STATISTIC_ID,
    "name": "AES Ohio Cost",
    "unit_of_measurement": COST_CURRENCY,
    "unit_class": None,
}


# ─── Entry point ───────────────────────────────────────────────────────────────

async def main():
    zip_path, bills_path = await download_usage_export()
    hourly_totals = parse_hourly_totals(zip_path)
    if not hourly_totals:
        log.warning("No hourly usage data parsed, nothing to import")
        return

    try:
        if not SUPERVISOR_TOKEN:
            raise RuntimeError("SUPERVISOR_TOKEN not set -- is 'homeassistant_api: true' configured?")
        ha_config = await get_ha_config()
        tz = ZoneInfo(ha_config["time_zone"])
        entries = compute_statistics_entries(hourly_totals, tz)
        bills = []
        if bills_path:
            try:
                bills = parse_bill_totals(bills_path)
            except Exception:
                log.warning("Could not read the bill-totals export -- skipping cost this run", exc_info=True)

        async with _ha_websocket() as ha:
            await import_statistic(ha, USAGE_METADATA, entries)
            if bills:
                # A cost problem must never cost the usage import, which has
                # already succeeded at this point.
                try:
                    await import_bill_cost(ha, bills, tz)
                except Exception:
                    log.exception("Cost statistic import failed -- will retry next run")
                ha_currency = ha_config.get("currency")
                if ha_currency and ha_currency != COST_CURRENCY:
                    log.warning(
                        "Home Assistant's currency is %s, but the cost statistic "
                        "is in %s -- the Energy Dashboard only offers cost "
                        "statistics in its own currency, so %s won't be "
                        "selectable until Settings -> System -> General -> "
                        "Currency is %s.",
                        ha_currency, COST_CURRENCY, COST_STATISTIC_ID, COST_CURRENCY,
                    )
    except Exception:
        log.exception("Statistics import failed -- will retry next run")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        log.exception("Run failed")
        sys.exit(1)
