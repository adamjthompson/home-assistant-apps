#!/usr/bin/env python3
"""
CenterPoint Energy Gas Usage
Logs into CenterPoint Energy's customer portal (persisting the browser
session across runs so 2FA isn't required every time), reads the natural-gas
billing-history table, and imports each meter-read cycle's usage into Home
Assistant's long-term statistics as an external statistic, so the Energy
Dashboard shows a correctly-dated gas consumption source.

Unlike this repo's ohio-aes add-on, CenterPoint's billing-history table
already reports both the period usage and the absolute cumulative meter
reading for each row, so there's no local ledger or cumulative-sum
reconstruction needed here -- each row is a fully self-contained statistic
entry. The usage column is labeled **CCF** directly on the real site (a
0.3.0-era assumption that it was Therms, needing an estimated conversion,
was wrong -- confirmed via a live run's own captured table header -- so no
conversion is applied; the scraped figures are used as-is and are exact,
not estimated).

Login, 2FA, and table-scrape selectors are all confirmed against real
markup captured from live runs, not guesses: CenterPoint uses Azure AD
B2C's default self-asserted sign-in template
(#signInName/#password/#rememberMe/#next are the platform's own field IDs).
The 2FA email (sender, subject, code format) is confirmed against a real
captured message -- it's Microsoft's own Azure B2C verification-email
service, not a centerpointenergy.com address. The full 2FA flow -- the MFA
method-choice page (a visible custom radio layer proxies a hidden real
field), the code-entry page's separate "Send Code" button (nothing is sent
until it's clicked), and the verify-code submission itself -- is confirmed
end-to-end against a live run that reused a session established by a prior
run's real login.
"""

import asyncio
import contextlib
import email as email_module
import imaplib
import logging
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from playwright.async_api import async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("centerpoint_gas")

# ─── Configuration ────────────────────────────────────────────────────────────

CENTERPOINT_USERNAME = os.environ["CENTERPOINT_USERNAME"]
CENTERPOINT_PASSWORD = os.environ["CENTERPOINT_PASSWORD"]
# Optional -- only ever needed if CenterPoint actually challenges a login
# with 2FA, which hasn't happened in any real run yet (repeated logins have
# all skipped it, cause unconfirmed). Not required for the add-on to work.
GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
# Opt-in inbox housekeeping: trash each 2FA email once its code has actually
# been accepted. Off by default -- deleting mail is destructive and not
# something to start doing to someone's mailbox without them asking. bashio
# renders a bool config option as the literal string "true"/"false".
DELETE_2FA_EMAIL = os.environ.get("DELETE_2FA_EMAIL", "false").strip().lower() == "true"
CYCLES_BACK = int(os.environ.get("CYCLES_BACK", 3))
# Whether the cost statistic includes the fixed monthly "Basic Charges"
# (on by default, so the Energy Dashboard's cost matches the bill).
COST_INCLUDE_BASIC_CHARGE = (
    os.environ.get("COST_INCLUDE_BASIC_CHARGE", "true").strip().lower() != "false"
)

CHROMIUM_PATH = os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium-browser")

# Confirmed via fetching the real login URL: CenterPoint's tenant/policy/
# client_id/redirect_uri are fixed, app-level identifiers, safe to hardcode.
# `state`/`nonce` are single-use per-request values though -- generated fresh
# per run (_build_login_url) rather than reusing any literal captured value.
_B2C_TENANT = "cnpcwecafprod.onmicrosoft.com"
_B2C_POLICY = "b2c_1a_signuporsignin"
_B2C_CLIENT_ID = "a6386527-7544-45d9-94e0-f0e22e480d15"
# Bare domain root, not the specific /myaccounts/Index sub-path this used to
# point at -- that sub-path is very likely why every single run all session
# logged a "Navigating to .../myaccounts/Index returned HTTP 404" warning
# (harmless in practice, since _goto_checked only warns, but pure noise).
# Contributed via a community fork; adopted directly since it's a plausible,
# low-risk fix for a real recurring symptom.
_B2C_REDIRECT_URI = "https://myaccount.centerpointenergy.com"


def _build_login_url():
    params = {
        "client_id": _B2C_CLIENT_ID,
        "redirect_uri": _B2C_REDIRECT_URI,
        "response_type": "id_token",
        "scope": "openid",
        "response_mode": "form_post",
        "state": secrets.token_urlsafe(24),
        "nonce": secrets.token_urlsafe(24),
    }
    return f"https://login.centerpointenergy.com/{_B2C_TENANT}/{_B2C_POLICY}/oauth2/v2.0/authorize?{urlencode(params)}"


# The billing-history URL needs account-specific MeterNumber/Installation
# query params that the SPA only resolves through its own client-side
# account-selection state -- confirmed via a live run that a fresh
# page.goto() straight to that URL (without those params, bypassing that
# state entirely) lands on a generic /Error/Index page instead of the real
# table. So rather than construct that URL ourselves, this replicates the
# real two-step click-through confirmed against the live site: from account
# home, click "View Usage" (-> /UsageView/Index?ShowMeterInfo=True&ST=Gas),
# then "View Historical Energy Usage" (-> the real, fully-populated
# /UsageView/UsageHistory?MeterNumber=...&Installation=...&Lob=20&... URL).
_USAGE_NAV_STEPS = ["View Usage", "View Historical Energy Usage"]


async def _safe_body_text(page, limit=2000):
    """document.body.innerText for diagnostics, tolerant of the page being
    mid-navigation.

    Confirmed necessary after a live run: a diagnostic snapshot taken right
    after a fast redirect (e.g. following the MFA method-choice page) can
    land in a transient window where <body> doesn't exist yet, or the whole
    execution context has been torn down -- either way raising a *new*
    error that masks whatever the original failure actually was. This must
    never itself crash, since it only exists to help explain a failure.
    """
    try:
        text = await page.evaluate(
            f"() => document.body ? document.body.innerText.slice(0, {limit}) : null"
        )
        return text if text is not None else "(page had no <body> yet -- likely mid-navigation)"
    except Exception as e:
        return f"(could not read page text, page was likely mid-navigation: {e})"


async def _navigate_to_billing_history(page):
    for step_text in _USAGE_NAV_STEPS:
        locator = page.get_by_text(step_text, exact=False)
        # Confirmed via a live run reaching this page for the first time
        # (everything before it, including the full 2FA flow, now works):
        # the account-summary page's body text was just the header and a
        # cookie-consent banner, with no dashboard content anywhere -- not
        # a CSS overlay hiding it, since that wouldn't remove text from
        # innerText, but the real content genuinely not rendered into the
        # DOM yet. locator.count() checks instantly with no wait at all
        # (unlike .click()'s own auto-wait), so a slow-rendering dashboard
        # here was always going to fail this check regardless of how long
        # it would've eventually taken. Wait explicitly instead.
        try:
            await locator.first.wait_for(state="visible", timeout=20_000)
        except Exception:
            body_snippet = await _safe_body_text(page)
            all_links = await page.evaluate(
                "() => Array.from(document.querySelectorAll('a')).map(a => a.innerText.trim()).filter(Boolean)"
            )
            log.error("Could not find the %r link on the current page.", step_text)
            log.error("Page URL: %s", page.url)
            log.error("Page body text: %r", body_snippet)
            log.error("All link texts found: %r", all_links)
            raise RuntimeError(f"Could not find the {step_text!r} link -- see debug output above")

        if step_text == _USAGE_NAV_STEPS[0]:
            # Confirmed from the account-summary DOM (Authorized User login):
            # each service card's "View Usage" is a button inside
            # <app-button id="accountCard_<service>ViewUsageLink_<account>">.
            # An account with electric and gas would have one per card, so
            # prefer the gas card's when it's there; plain text otherwise.
            gas_button = page.locator('[id^="accountCard_gasViewUsageLink_"] button')
            if await gas_button.count() > 0:
                locator = gas_button

        log.info("Clicking %r", step_text)
        await locator.first.click()
        await page.wait_for_load_state("load")


def _is_account_summary(url):
    return "/account-summary/" in urlsplit(url).path


def _load_account_url():
    try:
        with open(ACCOUNT_URL_PATH) as f:
            url = f.read().strip()
    except FileNotFoundError:
        return None
    return url if _is_account_summary(url) else None


def _save_account_url(url):
    if not url or not _is_account_summary(url):
        return
    try:
        with open(ACCOUNT_URL_PATH, "w") as f:
            f.write(url)
    except OSError as e:
        log.warning("Could not save the account-summary URL to %s: %s", ACCOUNT_URL_PATH, e)


async def _open_account_summary(page):
    """Make sure an account is selected, i.e. the page offers "View Usage".

    Confirmed via a live run with an Authorized User login (a separate My
    Account login the account holder grants access to): right after login
    the site lands on /account-summary/<id> just like the account holder's
    own login, but loading the site root again then stops on a bare
    "Welcome, <name>" page (Account(s) / Profile / Authorized Users links,
    no account selected), so "View Usage" never appears. The account
    holder's own login routes from the root to the account summary by
    itself, which is why this only matters for Authorized Users.

    Order of attempts: already on an account summary -> "View Usage" shows
    up on its own -> the account-summary URL saved from an earlier
    successful run -> the Account(s) page's first account-summary link.
    """
    if _is_account_summary(page.url):
        return
    try:
        await page.get_by_text(_USAGE_NAV_STEPS[0], exact=False).first.wait_for(
            state="visible", timeout=20_000,
        )
        return
    except Exception:
        pass

    saved_url = _load_account_url()
    if saved_url:
        log.info(
            "No account selected on the landing page (typical for an "
            "Authorized User login) -- opening the account summary saved "
            "from an earlier run"
        )
        await _goto_checked(page, saved_url, wait_until="load")
        try:
            await page.get_by_text(_USAGE_NAV_STEPS[0], exact=False).first.wait_for(
                state="visible", timeout=20_000,
            )
            return
        except Exception:
            # Not confirmed that the SPA renders an account summary from a
            # direct load of its URL; fall back to picking the account.
            log.warning(
                "The saved account summary didn't show %r -- picking the "
                "account from Account(s) instead", _USAGE_NAV_STEPS[0],
            )
            try:
                os.remove(ACCOUNT_URL_PATH)
            except OSError:
                pass

    accounts_link = page.get_by_role("link", name="Account(s)")
    if await accounts_link.count() == 0:
        return  # let _navigate_to_billing_history log the page for diagnosis
    log.info(
        "No account selected on the landing page (typical for an Authorized "
        "User login) -- opening Account(s) to pick the account"
    )
    await accounts_link.first.click()
    await page.wait_for_load_state("load")
    summary_link = page.locator('a[href*="/account-summary/"]')
    try:
        await summary_link.first.wait_for(state="visible", timeout=20_000)
    except Exception:
        links = await page.evaluate(
            "() => Array.from(document.querySelectorAll('a')).map("
            "a => [a.innerText.trim(), a.getAttribute('href')]).filter(l => l[0] || l[1])"
        )
        log.error("Could not find an account-summary link on the Account(s) page.")
        log.error("Page URL: %s", page.url)
        log.error("Page body text: %r", await _safe_body_text(page))
        log.error("All links found [text, href]: %r", links)
        raise RuntimeError(
            "Could not find an account to open on the Account(s) page -- see "
            "debug output above"
        )
    count = await summary_link.count()
    if count > 1:
        log.warning(
            "Found %d account-summary links on the Account(s) page -- using "
            "the first one", count,
        )
    await summary_link.first.click()
    await page.wait_for_load_state("load")


# `/data` is this add-on's own private persistent volume (unlike `/share`,
# provisioned automatically with no `map:` entry needed) -- appropriate here
# since this file holds live session credentials, not just app data.
SESSION_STATE_PATH = "/data/centerpoint_state.json"
# The account-summary URL from the last successful run. An Authorized User
# login lands on a page with no account selected, so later runs go straight
# here instead (see _open_account_summary).
ACCOUNT_URL_PATH = "/data/centerpoint_account_url.txt"

# `homeassistant_api: true` in config.yaml makes Supervisor inject this token
# and proxy these two hosts to HA Core -- no manual long-lived token needed.
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
SUPERVISOR_API_BASE = "http://supervisor/core/api"
SUPERVISOR_WS_URL = "ws://supervisor/core/websocket"

# New statistic_id (not the original `centerpoint_gas:cycle_usage`) --
# that one already has real kWh history imported. Changing its unit under
# the same ID risks HA either rejecting the metadata change or silently
# mixing kWh and CCF values together (CCF values are ~29x smaller than the
# equivalent kWh, which would look badly wrong on a chart). Migrating means
# removing the old kWh source from the Energy Dashboard and adding this one.
STATISTIC_ID = "centerpoint_gas:cycle_usage_ccf"
# Billed cost, from the billing table's Charges column (see
# compute_cost_entries). Not `centerpoint_gas:cycle_cost`: a community fork
# used that ID for a fixed-price estimate in "$", and this shouldn't mix
# with that history on an install that ran the fork.
COST_STATISTIC_ID = "centerpoint_gas:billed_cost"
# CenterPoint bills in US dollars. HA's Energy Dashboard only offers a cost
# statistic whose unit is HA's own configured currency code.
COST_CURRENCY = "USD"

# HA's Energy Dashboard gas-source unit picker accepts volume units
# (CCF/ft³/L/MCF/m³) and energy units (cal/Gcal/GJ/GWh/J/kcal/kJ/kWh/Mcal/MJ/
# mWh/MWh/TWh/Wh) -- confirmed directly against a real HA instance.
#
# NOTE: earlier versions (0.3.0-0.3.10) assumed this column was Therms and
# applied an estimated THERM_TO_CCF = 1.037 conversion (a commonly-cited
# industry-average heating value, not this account's real factor). A live
# run's own captured table header confirmed the real column is already
# labeled "CCF" directly -- CenterPoint reports it in the target unit
# already, so no conversion is needed or applied. If you were running an
# affected version, re-import with a wider `cycles_back` once to overwrite
# any previously-imported cycles that were inflated by that ~3.7% factor --
# HA's statistics import overwrites existing entries by date rather than
# duplicating them, so this self-corrects without a new statistic_id.


# ─── Gmail 2FA code retrieval ──────────────────────────────────────────────────
#
# CenterPoint's login sometimes (not always -- the device gets remembered
# between runs via SESSION_STATE_PATH) challenges with an emailed 2FA code.
# This polls Gmail via IMAP with an app password rather than the account
# password -- note this grants read access to the whole mailbox, not just
# CenterPoint's emails, since an app password can't be scoped narrower.
#
# Sender/subject/code-format confirmed against a real captured 2FA email:
# it's sent by Microsoft's own Azure B2C "IdentityExperienceFramework"
# verification-email service on CenterPoint's behalf (not from any
# centerpointenergy.com address, matching CenterPoint's B2C-based login),
# single-part text/html, quoted-printable encoded, body reading "Your code
# is: <6 digits>".

_2FA_SENDER = "msonlineservicesteam@microsoftonline.com"
_2FA_SUBJECT = "verification code"
_CODE_RE = re.compile(r"\b(\d{6})\b")


def _extract_email_text(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return part.get_payload(decode=True).decode(errors="ignore")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return part.get_payload(decode=True).decode(errors="ignore")
        return ""
    return msg.get_payload(decode=True).decode(errors="ignore")


def _search_gmail_for_code(after_time):
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        imap.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        imap.select("INBOX", readonly=True)
        # Confirmed via a live run: SINCE only compares calendar dates, and
        # IMAP servers bucket "which day" a message landed on using their
        # own reference timezone (Gmail's doesn't necessarily match UTC),
        # not the caller's. A run at 23:24 US-Eastern computed after_time
        # (UTC) as already past midnight -- "16-Aug-2026" -- and the search
        # came back completely empty despite the code email genuinely
        # having arrived, because Gmail's own day-bucketing for a message
        # received a few hours past UTC midnight can still land it on the
        # prior day. Subtracting a 2-day buffer here only ever widens the
        # candidate set; the actual correctness filter is the exact
        # timestamp comparison below (msg_time < after_time), which is
        # unaffected by this and still can't accept a stale code.
        since_str = (after_time - timedelta(days=2)).strftime("%d-%b-%Y")
        status, data = imap.search(
            None, f'(SINCE "{since_str}" FROM "{_2FA_SENDER}" SUBJECT "{_2FA_SUBJECT}")'
        )
        if status != "OK" or not data or not data[0]:
            # Diagnostic added after a run timed out despite the user
            # confirming a real, correctly-addressed/subjected email had
            # arrived -- coinciding with an HA 2026.8 update, so a container
            # clock/timezone regression affecting `after_time` (used for
            # both this search and the per-message time filter below) is a
            # real candidate worth being able to see directly, not guessed
            # blindly.
            log.info(
                "Gmail IMAP search (SINCE %s, FROM %s, SUBJECT %r) returned "
                "no messages at all (status=%s)",
                since_str, _2FA_SENDER, _2FA_SUBJECT, status,
            )
            return None, None
        message_ids = data[0].split()
        log.info(
            "Gmail IMAP search (SINCE %s) found %d candidate message(s); "
            "after_time (the filter floor) is %s",
            since_str, len(message_ids), after_time.isoformat(),
        )
        for message_id in reversed(message_ids):
            status, msg_data = imap.fetch(message_id, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            msg = email_module.message_from_bytes(msg_data[0][1])
            msg_time = email_module.utils.parsedate_to_datetime(msg["Date"])
            if msg_time < after_time:
                log.info(
                    "Skipping candidate message dated %s -- before "
                    "after_time %s", msg_time.isoformat(), after_time.isoformat(),
                )
                continue
            match = _CODE_RE.search(_extract_email_text(msg))
            if match:
                # Message-ID rather than the sequence number/UID this loop is
                # iterating: sequence numbers are only meaningful within this
                # one selected-mailbox session, and the delete happens later,
                # over a separate connection, after the code is accepted.
                # Message-ID is stable and re-searchable. It's a required
                # header in practice but not guaranteed present, so the
                # delete path treats a missing one as "nothing to delete"
                # rather than assuming.
                return match.group(1), msg.get("Message-ID")
        return None, None
    finally:
        imap.logout()


def _delete_gmail_message(message_id):
    r"""Move the 2FA email identified by `message_id` to Gmail's Trash.

    Best-effort by design -- every caller runs this *after* a successful
    login, so a failure here is inbox clutter, never a failed run.

    Note this is Gmail-specific (as is the rest of this module's IMAP path,
    which hardcodes imap.gmail.com): on Gmail, a plain \Deleted + EXPUNGE in
    INBOX just removes the INBOX label -- archiving the message rather than
    deleting it. Copying to the Trash mailbox is what actually trashes it,
    and Gmail treats Trash as exclusive, so the copy removes it from INBOX
    on its own. From there Google's own 30-day Trash retention applies; this
    deliberately doesn't hard-purge.
    """
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        imap.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        trash = _find_trash_mailbox(imap)
        if not trash:
            log.warning(
                "Could not identify the Gmail Trash mailbox -- leaving the "
                "2FA email in place."
            )
            return False
        # Writable this time; the code-search select() above stays readonly.
        status, _ = imap.select("INBOX", readonly=False)
        if status != "OK":
            log.warning("Could not open INBOX writable (status=%s)", status)
            return False
        status, data = imap.search(None, f'(HEADER Message-ID "{message_id}")')
        if status != "OK" or not data or not data[0]:
            log.warning(
                "2FA email %s not found on the delete pass (status=%s) -- "
                "already moved or deleted?", message_id, status,
            )
            return False
        deleted = 0
        for msg_num in data[0].split():
            status, _ = imap.copy(msg_num, trash)
            if status != "OK":
                log.warning(
                    "Copying the 2FA email to %s failed (status=%s)",
                    trash, status,
                )
                continue
            # Gmail's Trash is exclusive, so the copy above should already
            # have pulled it out of INBOX. Clearing the INBOX copy is a
            # cheap hedge in case that behaviour doesn't hold (a non-default
            # IMAP setting, say) and costs nothing when it's a no-op.
            imap.store(msg_num, "+FLAGS", "\\Deleted")
            deleted += 1
        if deleted:
            imap.expunge()
            log.info("Moved the used 2FA email to %s", trash)
            return True
        return False
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _find_trash_mailbox(imap):
    r"""Locate the Trash mailbox by its SPECIAL-USE \Trash attribute.

    Not hardcoded to "[Gmail]/Trash" because Gmail localises those folder
    names per account language (e.g. "[Gmail]/Papelera"), which would make a
    literal string silently wrong for non-English accounts. Gmail advertises
    SPECIAL-USE, so the attribute is the portable way to ask; the English
    default is kept only as a last-resort fallback.
    """
    status, mailboxes = imap.list()
    if status == "OK" and mailboxes:
        for entry in mailboxes:
            if isinstance(entry, bytes):
                entry = entry.decode(errors="ignore")
            if "\\Trash" in entry:
                # Format: (\HasNoChildren \Trash) "/" "[Gmail]/Trash"
                parts = entry.rsplit(' "', 1)
                if len(parts) == 2:
                    return '"' + parts[1]
    return '"[Gmail]/Trash"'


async def delete_2fa_email(message_id):
    if not message_id:
        log.warning(
            "delete_2fa_email is enabled but the 2FA email had no Message-ID "
            "header -- nothing to delete against."
        )
        return
    try:
        await asyncio.to_thread(_delete_gmail_message, message_id)
    except Exception:
        # Deliberately swallowed: the login already succeeded by this point,
        # and failing the whole run over inbox housekeeping would be worse
        # than leaving one email behind.
        log.warning("Could not delete the used 2FA email", exc_info=True)


async def fetch_2fa_code(after_time, timeout_seconds=60, poll_interval=5):
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            "CenterPoint is asking for a 2FA code, but gmail_address/"
            "gmail_app_password aren't configured -- set both in this "
            "add-on's config to enable automatic code retrieval, or log "
            "into CenterPoint manually once from the same network to "
            "refresh the remembered-device session."
        )
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        code, message_id = await asyncio.to_thread(_search_gmail_for_code, after_time)
        if code:
            return code, message_id
        await asyncio.sleep(poll_interval)
    raise RuntimeError("Timed out waiting for CenterPoint's 2FA code email")


# ─── Browser automation ───────────────────────────────────────────────────────

async def _goto_checked(page, url, **kwargs):
    """page.goto() that logs (but does not fail on) a non-2xx/3xx response.

    Originally raised unconditionally on a bad status, added after a live
    run where CenterPoint's account-home URL returned a plain HTTP 404 with
    a genuinely broken/empty page. But a *second* live run showed this
    site's B2C login redirect can report HTTP 404 on a completely normal,
    fully-working sign-in page too (very likely a client-side-routed SPA
    quirk, where the server 404s the literal path while the SPA's own JS
    still renders the correct page) -- so the raw status code alone isn't a
    reliable signal on this site and raising on it produces false
    positives. Downstream content-based checks (_needs_login,
    _navigate_to_billing_history's own diagnostics) are the real source of
    truth for whether something is actually broken; this only logs the
    status code as a diagnostic breadcrumb.
    """
    response = await page.goto(url, **kwargs)
    if response is not None and response.status >= 400:
        log.warning(
            "Navigating to %s returned HTTP %d -- continuing, since this "
            "site is known to report misleading status codes on otherwise "
            "working pages; downstream checks will catch it if this page "
            "is genuinely broken.",
            url, response.status,
        )
    return response


async def _needs_login(page):
    # Confirmed real domain/field for CenterPoint's Azure B2C sign-in page.
    if "login.centerpointenergy.com" in page.url:
        return True
    return await page.locator("#signInName").count() > 0


async def _page_is_blank(page):
    # Contributed via a community fork. A reused session that's expired server-side may
    # render a totally blank account-home page (no content, no links)
    # instead of redirecting to login, which _needs_login alone wouldn't
    # catch (it only checks for the login domain or #signInName) -- that
    # would otherwise surface several steps later as a confusing "couldn't
    # find the View Usage link" failure, the same category of bug this
    # whole login flow has hit repeatedly. Adopted as a low-risk hedge.
    try:
        await page.wait_for_function(
            "() => (document.body ? document.body.innerText.trim().length : 0) > 0 "
            "|| document.querySelectorAll('a').length > 0",
            timeout=8_000,
        )
        return False
    except Exception:
        body_snippet = await _safe_body_text(page)
        log.info("Account-home page is blank -- treating as expired session. Body: %r", body_snippet)
        return True


async def _login_with_2fa(page):
    login_start_time = datetime.now(timezone.utc)
    log.info("Logging into CenterPoint Energy")
    # #signInName / #password / #rememberMe / #next are confirmed real field
    # IDs from CenterPoint's actual Azure B2C sign-in template (Microsoft's
    # own self-asserted attribute IDs, not guesses). Checking #rememberMe is
    # very likely what controls whether future logins skip 2FA.
    await page.fill("#signInName", CENTERPOINT_USERNAME)
    await page.fill("#password", CENTERPOINT_PASSWORD)
    if await page.locator("#rememberMe").count() > 0:
        await page.check("#rememberMe")
    await page.click("#next")

    # The self-asserted form submits via an async JS handler (an AJAX POST,
    # not a plain form POST -- see the module docstring), so
    # wait_for_load_state("networkidle") alone can resolve before that
    # round-trip actually finishes and redirects away. Waiting explicitly for
    # the browser to leave the login domain is a much more reliable signal
    # that the attempt actually completed -- confirmed necessary after a real
    # run where "networkidle" resolved while still sitting on the unsubmitted
    # sign-in page, and the code below wrongly read that as "no 2FA needed".
    #
    # BUT: credentials being accepted can lead to two different outcomes,
    # both still served from login.centerpointenergy.com -- a direct
    # redirect away (no MFA), or an MFA method-choice page ("Multi-factor
    # Authentication", confirmed via a real screenshot of a manual login).
    # Waiting only for "left the login domain" would misdiagnose a real MFA
    # challenge as a failed/stuck login, since the method-choice page (and
    # whatever code-entry page follows it) never leaves that domain until
    # after MFA actually completes.
    try:
        await page.wait_for_function(
            "() => !location.host.includes('login.centerpointenergy.com') || "
            "(document.body && document.body.innerText.includes('Multi-factor Authentication'))",
            timeout=30_000,
        )
    except Exception:
        body_snippet = await _safe_body_text(page)
        log.error(
            "Still on the login page 30s after submitting -- likely bad "
            "credentials or an on-page validation error. Page text: %r",
            body_snippet,
        )
        raise RuntimeError("Login did not proceed past the sign-in page -- see logged page text above")

    # "networkidle" is unreliable on real-world sites (confirmed via a live
    # run: it hung the full 30s timeout here even though "load" had already
    # fired) -- many pages have persistent background network activity
    # (analytics, heartbeats, etc.) that never goes fully idle. "load" is a
    # much more robust signal that the page itself is actually usable.
    await page.wait_for_load_state("load")

    # Confirmed via a live run: the "Multi-factor Authentication" text can
    # match mid-navigation (the page was still being replaced), and the very
    # next locator call then died with "Execution context was destroyed".
    # Wait for the method-choice controls to actually be attached (or for a
    # redirect off the login domain) before touching the page.
    try:
        await page.wait_for_function(
            "() => !location.host.includes('login.centerpointenergy.com') || "
            "document.querySelector('#custom_email, #mfaMethod_email, #verificationCode')",
            timeout=30_000,
        )
    except Exception:
        body_snippet = await _safe_body_text(page)
        all_inputs = await page.evaluate(
            "() => Array.from(document.querySelectorAll('input, button')).map("
            "i => ({tag: i.tagName, name: i.name, id: i.id, type: i.type}))"
        )
        log.error(
            "MFA controls never appeared 30s after the credentials submit. "
            "URL: %s -- Page text: %r", page.url, body_snippet,
        )
        log.error("All input/button elements found: %r", all_inputs)
        raise RuntimeError(
            "Unrecognized page after the credentials submit -- see logged "
            "URL/page text above"
        )
    await page.wait_for_load_state("load")

    if "login.centerpointenergy.com" not in page.url:
        log.info("No 2FA challenge -- device appears to be remembered")
        return

    # MFA method-choice page confirmed via a real screenshot: "Phone" is
    # pre-selected by default, but we can only retrieve a code via Gmail
    # IMAP, not SMS/phone, so Email must be explicitly selected.
    #
    # The real DOM (captured directly from a live run) confirms why the
    # earlier click-based selection wasn't reliable: this page renders the
    # actual B2C self-asserted field (name="mfaMethod", ids
    # #mfaMethod_phone/#mfaMethod_email) inside
    # `<div id="attributeList" class="attr" style="display: none;">` --
    # entirely hidden, not the real interactive control. CenterPoint
    # replaces it visually with a custom-styled, genuinely visible layer
    # (`.custom-mfa-container`, name="customMfaMethod", ids
    # #custom_phone/#custom_email) that a real user actually clicks.
    # Checking #custom_email first (a normal, non-forced check, since it's
    # genuinely visible) fires whatever real click/change handlers
    # CenterPoint wired to it -- the same interaction path a human takes.
    # #mfaMethod_email is then also force-checked as a redundant safety
    # net, in case the hidden field isn't kept in sync purely by that
    # handler and the form submission still reads it directly.
    log.info("MFA method-choice page detected, selecting Email")
    # A live run's own diagnostic logging (added below) caught this
    # selection genuinely failing to stick on one run -- both
    # #custom_email and #mfaMethod_email came back unchecked afterward,
    # leaving neither Phone nor Email selected and permanently disabling
    # Send Code. This had worked reliably on every other run, so it reads
    # as a one-off UI re-render race (the page reverting a forced check on
    # its own controlled input) rather than a logic bug -- retries with
    # verification instead of assuming a single attempt always sticks.
    for attempt in range(1, 4):
        try:
            custom_email = page.locator("#custom_email")
            if await custom_email.count() > 0:
                try:
                    await custom_email.first.click()
                except Exception as e:
                    log.warning("Could not click #custom_email (attempt %d): %s", attempt, e)
            else:
                log.warning("#custom_email not found on the MFA method-choice page")

            mfa_email = page.locator("#mfaMethod_email")
            if await mfa_email.count() > 0:
                try:
                    await mfa_email.first.check(force=True)
                except Exception as e:
                    log.warning("Could not force-check #mfaMethod_email (attempt %d): %s", attempt, e)
            else:
                log.warning("#mfaMethod_email not found on the MFA method-choice page")

            custom_checked = await custom_email.is_checked() if await custom_email.count() > 0 else False
            mfa_checked = await mfa_email.is_checked() if await mfa_email.count() > 0 else False
        except Exception as e:
            # A late navigation can still destroy the execution context
            # mid-attempt; let the page settle and retry rather than failing.
            log.warning("Email selection attempt %d interrupted: %s", attempt, e)
            await page.wait_for_load_state("load")
            continue
        log.info(
            "Post-selection checked state (attempt %d) -- custom_email: %s, "
            "mfaMethod_email: %s",
            attempt, custom_checked, mfa_checked,
        )
        if custom_checked or mfa_checked:
            break
        await page.wait_for_timeout(500)
    else:
        log.warning(
            "Email selection never stuck after 3 attempts -- proceeding "
            "anyway. Send Code will likely stay disabled if neither method "
            "ended up selected."
        )

    # Confirmed via the real DOM: this page's submit button is
    # `<button id="continue" type="submit" form="attributeVerification">`,
    # not #next (that id belongs to the earlier sign-in page). Falls back
    # to text matching only if a future page revision changes the id.
    continue_button = page.locator("#continue")
    if await continue_button.count() == 0:
        continue_button = page.get_by_role("button", name="Continue")
    await continue_button.first.click()

    # Confirmed via a live run: clicking Continue shows a "Please Wait...
    # do not close this window" processing overlay while the code is
    # actually being sent -- the same class of issue as the initial
    # credentials submission (an async JS handler, not a plain page load),
    # so wait_for_load_state("load") alone can resolve before that overlay
    # clears and the real next page replaces it. Wait for the overlay text
    # to disappear first; fall through to the diagnostic dump below either
    # way if it doesn't within the timeout, same pattern as
    # scrape_billing_history's wait for "Reading Date".
    try:
        await page.wait_for_function(
            "() => !document.body || !document.body.innerText.includes('Please Wait')",
            timeout=30_000,
        )
    except Exception:
        pass
    await page.wait_for_load_state("load")

    # Confirmed via a live run's diagnostic dump: this field's `name`
    # attribute is blank ({'name': '', 'id': 'verificationCode', ...}), so
    # input[name="verificationCode"] could never match -- #verificationCode
    # (by id) is correct, matching the same convention already confirmed
    # for #signInName/#password/#rememberMe/#next. The same dump also
    # showed this page re-displays a #signInName field alongside the code
    # field -- filled defensively (only if present, enabled, and empty)
    # since it's unclear whether it's a read-only display or a real input.
    #
    # Root cause of three straight runs with correct Email selection but no
    # email ever arriving, confirmed via a real DOM capture: this page
    # pre-renders #verificationCode in the DOM already (so the old
    # `.count() > 0` check here was always true) but it starts out
    # `disabled`, and CenterPoint doesn't actually send anything until a
    # separate "Send Code" button
    # (#..._but_send_code, class="sendCode") is clicked. The previous code
    # had no idea this button existed and went straight to polling Gmail
    # for a code that was never requested. Click it first, then wait for
    # the field to actually become enabled before treating a code as sent.
    if await page.locator("#verificationCode").count() > 0:
        send_code_button = page.locator(
            "#PromptEmailPage-Step-01-OtpEmailVerificationControl_but_send_code"
        )
        if await send_code_button.count() == 0:
            send_code_button = page.get_by_role("button", name="Send Code")
        if await send_code_button.count() > 0:
            log.info("Clicking Send Code to actually trigger the 2FA email")
            await send_code_button.first.click()
        else:
            log.warning(
                "Send Code button not found -- CenterPoint may have already "
                "sent a code, or this page revision has changed."
            )

        try:
            await page.wait_for_function(
                "() => { const el = document.querySelector('#verificationCode');"
                " return el && !el.disabled; }",
                timeout=15_000,
            )
        except Exception:
            log.warning(
                "#verificationCode is still disabled 15s after clicking Send "
                "Code -- proceeding anyway, since fetch_2fa_code's own "
                "timeout is the real signal of whether this worked."
            )

        log.info("2FA challenge detected, fetching code from Gmail")
        code, code_message_id = await fetch_2fa_code(after_time=login_start_time)

        signin_field = page.locator("#signInName")
        if await signin_field.count() > 0 and not await signin_field.is_disabled():
            if not await signin_field.input_value():
                await signin_field.fill(CENTERPOINT_USERNAME)

        await page.fill("#verificationCode", code)
        # Confirmed via the same DOM capture as the Send Code button above:
        # this page's real submit control is #..._but_verify_code
        # (class="verifyCode"), not #next -- #next belongs to the earlier
        # sign-in page's form, not this one.
        submit_button = page.locator(
            "#PromptEmailPage-Step-01-OtpEmailVerificationControl_but_verify_code"
        )
        if await submit_button.count() == 0:
            submit_button = page.get_by_role("button", name="Verify Code")
        await submit_button.first.click()

        # Confirmed via a live run: clicking Verify Code did not raise any
        # error, yet the run failed two steps later back on the plain
        # sign-in page instead of an authenticated one -- the same async-
        # submission race already fixed twice earlier in this exact flow
        # (credentials submit, then the MFA method-choice Continue click).
        # This page even has its own `<div class="working">` spinner
        # element, confirming the verification itself is async here too.
        # wait_for_load_state("load") alone can resolve before that
        # finishes, and scrape_gas_usage's own immediate re-navigation back
        # to account home right after this function returns then interrupts
        # whatever redirect was still in flight, restarting the OAuth
        # dance from scratch. Wait to actually leave the login domain
        # before returning.
        try:
            await page.wait_for_function(
                "() => !location.host.includes('login.centerpointenergy.com')",
                timeout=30_000,
            )
        except Exception:
            body_snippet = await _safe_body_text(page)
            log.error(
                "Still on the login domain 30s after submitting the "
                "verification code -- likely an invalid/expired code (the "
                "page text below should say so directly if that's the "
                "case), or the submission didn't register. URL: %s -- "
                "Page text: %r",
                page.url, body_snippet,
            )
            raise RuntimeError(
                "Verification-code submission did not leave the login "
                "domain -- see logged page text above"
            )
        await page.wait_for_load_state("load")

        # Only here, past the wait above -- leaving the login domain is this
        # flow's own definition of "the code was accepted". Deleting any
        # earlier would throw away an email that's still needed if the
        # submission turns out to have failed and the code has to be re-read.
        if DELETE_2FA_EMAIL:
            await delete_2fa_email(code_message_id)
    elif "login.centerpointenergy.com" in page.url:
        body_snippet = await _safe_body_text(page)
        all_inputs = await page.evaluate(
            "() => Array.from(document.querySelectorAll('input')).map("
            "i => ({name: i.name, id: i.id, type: i.type}))"
        )
        log.error(
            "Still on the login domain after the MFA method choice, and no "
            "known verification-code field found. Page text: %r", body_snippet,
        )
        log.error("All input fields found: %r", all_inputs)
        raise RuntimeError("Could not find the verification-code field -- see debug output above")


async def scrape_billing_history(page):
    # Confirmed via a live run's own captured table: Reading Date / Meter
    # Reading / CCF / Charges columns. (Earlier versions looked for
    # "Therms" here, based on an unconfirmed guess that turned out wrong --
    # the real column is labeled "CCF" directly, which is also why the
    # THERM_TO_CCF conversion above this function was removed entirely.)
    # Matches by visible header text rather than a guessed CSS selector,
    # which should be more resilient to markup changes.
    #
    # Wait explicitly for the header text rather than relying solely on
    # "networkidle" from the caller's page.goto -- a client-rendered table
    # can still finish rendering a moment after the network itself goes
    # quiet.
    try:
        await page.get_by_text("Reading Date", exact=False).first.wait_for(timeout=15_000)
    except Exception:
        pass  # fall through to the diagnostic dump below either way

    result = await page.evaluate(
        """
        () => {
            const tables = Array.from(document.querySelectorAll('table'));
            for (const table of tables) {
                const headerText = table.innerText.slice(0, 500);
                if (headerText.includes('Reading Date') && headerText.includes('CCF')) {
                    return {
                        rows: Array.from(table.querySelectorAll('tbody tr')).map(
                            tr => Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim())
                        ),
                    };
                }
            }
            return {
                rows: null,
                tableCount: tables.length,
                tableSnippets: tables.map(t => t.innerText.slice(0, 200)),
                bodySnippet: document.body ? document.body.innerText.slice(0, 2000) : null,
            };
        }
        """
    )
    if result["rows"] is None:
        # Logged rather than saved to a file (this add-on deliberately
        # doesn't write debug screenshots/HTML to disk) -- enough to diagnose
        # from the container log without needing a separate artifact.
        log.error("Page URL when the table wasn't found: %s", page.url)
        log.error("Found %d <table> element(s) on the page", result.get("tableCount", 0))
        for i, snippet in enumerate(result.get("tableSnippets", [])):
            log.error("  table[%d] text: %r", i, snippet)
        log.error("Page body text snippet: %r", result.get("bodySnippet", ""))
        raise RuntimeError(
            "Could not find the billing-history table on the page -- the real "
            "page structure doesn't match what scrape_billing_history expects, "
            "see the debug output logged above and update this function"
        )
    return result["rows"]


async def scrape_gas_usage():
    # Confirmed via live runs: a stale saved session can leave the account
    # site's MSAL state stuck, so every successful login just bounces back to
    # a fresh sign-in page. If a run with a saved session fails, discard the
    # session and retry once from a clean browser.
    if not os.path.exists(SESSION_STATE_PATH):
        return await _scrape_gas_usage_once()
    try:
        return await _scrape_gas_usage_once()
    except Exception:
        log.warning(
            "Run with saved session failed -- deleting %s and retrying once "
            "with a clean browser session", SESSION_STATE_PATH,
        )
        try:
            os.remove(SESSION_STATE_PATH)
        except FileNotFoundError:
            pass
        return await _scrape_gas_usage_once()


async def _scrape_gas_usage_once():
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=CHROMIUM_PATH,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        storage_state = SESSION_STATE_PATH if os.path.exists(SESSION_STATE_PATH) else None
        context = await browser.new_context(storage_state=storage_state)
        # Confirmed via a live run's navigation log: the account site now
        # ships the disable-devtool library, which logged "You don't have
        # permission to use DEVTOOL!【type = 6】" and then immediately
        # redirected to B2C logout -- right after a successful login had
        # already returned an auth code. Type 6 is its performance detector:
        # it times console.table vs console.log on a large array, and
        # Playwright's CDP console subscription makes console.table slow
        # enough to trip it. Making console.table a no-op before any page
        # script runs keeps that timing ratio from ever triggering.
        await context.add_init_script("console.table = function () {};")
        page = await context.new_page()
        # Diagnostic: live runs showed a successful-looking login bouncing
        # straight back to a fresh sign-in page, even from a clean session.
        # B2C reports failures back to the redirect URI as #error=... in the
        # fragment, which the account site then silently restarts from --
        # log every main-frame navigation (fragment included) so that
        # reason is visible.
        page.on(
            "framenavigated",
            lambda frame: frame == page.main_frame
            and log.info("Navigated: %s", frame.url[:600]),
        )
        # Remember the account summary this run reaches, so the next run can
        # go straight back to it (see _open_account_summary).
        seen = {}
        page.on(
            "framenavigated",
            lambda frame: frame == page.main_frame
            and _is_account_summary(frame.url)
            and seen.update(account_url=frame.url),
        )

        try:
            log.info("Navigating to account home")
            await _goto_checked(page, _B2C_REDIRECT_URI, wait_until="load")

            if await _needs_login(page) or await _page_is_blank(page):
                if "login.centerpointenergy.com" not in page.url:
                    # The app didn't auto-redirect us to the sign-in page --
                    # navigate there explicitly rather than assume it always
                    # will.
                    log.info("Not auto-redirected to login -- navigating there directly")
                    await _goto_checked(page, _build_login_url(), wait_until="load")
                await _login_with_2fa(page)
                # Login normally ends on the account summary already.
                # Reloading the root from there loses the selected account
                # for an Authorized User login, so only do it when needed.
                if not _is_account_summary(page.url):
                    await _goto_checked(page, _B2C_REDIRECT_URI, wait_until="load")

            await _open_account_summary(page)
            await _navigate_to_billing_history(page)
            raw_rows = await scrape_billing_history(page)
            # Re-save after every successful run (login or reused session)
            # so the trust window keeps extending.
            await context.storage_state(path=SESSION_STATE_PATH)
            _save_account_url(seen.get("account_url"))
            return raw_rows
        except Exception:
            log.exception("Automation failed")
            raise
        finally:
            await browser.close()


# ─── Table parsing ─────────────────────────────────────────────────────────────

# Confirmed via a live run's own captured rows: the real format has a space
# after the comma ("Jul 06, 2026"), not "Jul 06,2026" as originally assumed.
_ROW_DATE_FORMAT = "%b %d, %Y"


def _parse_money(text):
    """'$1,234.56' -> 1234.56; '($5.00)' or '-$5.00' -> -5.0; None if the
    cell is missing or isn't a dollar amount."""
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


def parse_billing_rows(raw_rows):
    # Columns, confirmed against live billing-history tables: Reading Date,
    # Meter Reading, CCF, Charges, Basic Charges. Charges is the cycle's
    # whole gas bill, Basic Charges included (a 4 CCF cycle billed $30.35
    # against a $19.50 basic charge). Some accounts may not show the Basic
    # Charges column at all.
    entries = []
    for row in raw_rows:
        if len(row) < 3:
            continue
        reading_date_str, meter_reading_str, ccf_str = row[0], row[1], row[2]
        try:
            reading_date = datetime.strptime(reading_date_str.strip(), _ROW_DATE_FORMAT).date()
        except ValueError:
            log.warning("Skipping row with unrecognized date format: %r", reading_date_str)
            continue
        entries.append({
            "date": reading_date,
            "meter_reading": float(meter_reading_str.replace(",", "")),
            "ccf": float(ccf_str.replace(",", "")),
            "charges": _parse_money(row[3]) if len(row) > 3 else None,
            "basic_charges": _parse_money(row[4]) if len(row) > 4 else None,
        })
    return entries


# ─── Statistics import ─────────────────────────────────────────────────────────

def compute_statistics_entries(billing_rows, tz):
    """Spread each cycle's usage evenly across the days between meter reads.

    CenterPoint only ever gives us one cumulative reading per ~30-day cycle,
    so there's no real information about how usage actually varied within a
    cycle -- this divides each cycle's total evenly across its days (an
    estimate, logged as such) so the Energy Dashboard's daily view shows
    something continuous instead of one spike every ~30 days followed by
    zeroes. Each day's cumulative `sum` still lands exactly on the real
    meter reading at the cycle's actual boundary, so weekly/monthly views
    (which just sum whatever's in range) are unaffected either way.

    The oldest row has no prior reading to anchor a real cycle length
    against, so it's imported as a single-day entry on its own reading date
    rather than guessing how long that first cycle ran.
    """
    ordered = sorted(billing_rows, key=lambda r: r["date"])
    entries = []

    for i, row in enumerate(ordered):
        cur_date = row["date"]
        cur_sum_ccf = row["meter_reading"]

        if i == 0:
            start = datetime.combine(cur_date, datetime.min.time()).replace(tzinfo=tz)
            entries.append({
                "start": start.isoformat(),
                "state": row["ccf"],
                "sum": cur_sum_ccf,
            })
            continue

        prev_date = ordered[i - 1]["date"]
        prev_sum_ccf = ordered[i - 1]["meter_reading"]
        cycle_days = (cur_date - prev_date).days
        if cycle_days <= 0:
            log.warning("Skipping row with non-increasing reading date: %s", cur_date)
            continue

        daily_ccf = round((cur_sum_ccf - prev_sum_ccf) / cycle_days, 3)
        log.info(
            "Spreading %.3f CCF evenly across %d day(s) between %s and %s "
            "(%.3f CCF/day -- an averaged estimate at the daily level only; "
            "the cycle total itself is the real metered figure, not "
            "estimated)",
            cur_sum_ccf - prev_sum_ccf, cycle_days, prev_date, cur_date, daily_ccf,
        )

        for day_offset in range(1, cycle_days + 1):
            day = prev_date + timedelta(days=day_offset)
            start = datetime.combine(day, datetime.min.time()).replace(tzinfo=tz)
            # Land exactly on the real cumulative reading on the actual
            # meter-read date, rather than compounding rounding error
            # across the cycle.
            day_sum_ccf = (
                cur_sum_ccf if day_offset == cycle_days
                else round(prev_sum_ccf + daily_ccf * day_offset, 3)
            )
            entries.append({
                "start": start.isoformat(),
                "state": daily_ccf,
                "sum": day_sum_ccf,
            })

    return entries


def compute_cost_entries(windowed_rows, tz, has_anchor_row):
    """Billed cost per day, aligned day for day with compute_statistics_entries.

    Each cycle's Charges (optionally minus Basic Charges) is spread evenly
    across the days between meter reads, the same way usage is, so daily,
    monthly and total cost line up with usage in the Energy Dashboard. This
    is the real billed amount, so rate changes, the monthly basic charge,
    taxes and fees are all included without any configured price -- a
    community fork's fixed `cost_per_ccf` approach can't capture those (one
    reporter's bills ranged from about $1.10 to $2.70 per CCF).

    `sum` starts at 0 just before the first returned entry; import_statistic
    shifts it onto the statistic's existing running total. Returns None if a
    needed Charges value is missing, rather than importing a partial cost.
    """
    rows = sorted(windowed_rows, key=lambda r: r["date"])

    def cycle_cost(row):
        if row["charges"] is None:
            return None
        if COST_INCLUDE_BASIC_CHARGE:
            return row["charges"]
        if row["basic_charges"] is None:
            log.warning(
                "No Basic Charges value for the %s row -- its cost includes "
                "the basic charge even though cost_include_basic_charge is "
                "off", row["date"],
            )
            return row["charges"]
        return row["charges"] - row["basic_charges"]

    entries = []
    running = 0.0
    for i, row in enumerate(rows):
        if i == 0 and has_anchor_row:
            continue  # only anchors the next cycle's start date
        cost = cycle_cost(row)
        if cost is None:
            log.warning(
                "No Charges value for the %s row -- skipping the cost "
                "statistic this run", row["date"],
            )
            return None
        if i == 0:
            # Same single-day treatment as the usage entry for this row.
            running += cost
            start = datetime.combine(row["date"], datetime.min.time()).replace(tzinfo=tz)
            entries.append({"start": start.isoformat(), "state": round(cost, 4), "sum": round(running, 4)})
            continue

        prev_date = rows[i - 1]["date"]
        cycle_days = (row["date"] - prev_date).days
        if cycle_days <= 0:
            continue  # compute_statistics_entries skips (and logs) it too
        daily = cost / cycle_days
        for day_offset in range(1, cycle_days + 1):
            day = prev_date + timedelta(days=day_offset)
            start = datetime.combine(day, datetime.min.time()).replace(tzinfo=tz)
            day_sum = running + (cost if day_offset == cycle_days else daily * day_offset)
            entries.append({"start": start.isoformat(), "state": round(daily, 4), "sum": round(day_sum, 4)})
        running += cost
    return entries


async def get_ha_config():
    headers = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{SUPERVISOR_API_BASE}/config", headers=headers) as resp:
            resp.raise_for_status()
            return await resp.json()


# How far back to look for a statistic's existing running total before an
# import. The billing table holds at most 24 rows (~2 years), so a window
# this long always reaches whatever an earlier run imported.
_PRIOR_SUM_LOOKBACK_DAYS = 800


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


async def _last_sum_before(ha, statistic_id, before):
    """The (start, sum) of the statistic's last entry starting before
    `before`, or None if there isn't one."""
    result = await ha.call({
        "type": "recorder/statistics_during_period",
        "start_time": (before - timedelta(days=_PRIOR_SUM_LOOKBACK_DAYS)).isoformat(),
        "end_time": before.isoformat(),
        "statistic_ids": [statistic_id],
        "period": "hour",
        "types": ["sum"],
    })
    rows = [r for r in (result or {}).get(statistic_id, []) if r.get("sum") is not None]
    if not rows:
        return None
    last = max(rows, key=lambda r: _stat_start_to_datetime(r["start"]))
    return _stat_start_to_datetime(last["start"]), float(last["sum"])


def _rebase_sums(entries, statistic_id, baseline, prior, tz, decimals):
    """Shift each entry's `sum` onto the statistic's own running total.

    Confirmed via a user report (GitHub issue #4): the Energy Dashboard
    counts a statistic's *first* `sum` in full as consumption. Earlier
    versions imported the absolute meter reading as `sum`, so the first
    imported day showed the meter's entire lifetime reading (~1,340 CCF on
    that account) as one day's usage, and the dashboard total was just the
    latest meter reading.

    `baseline` is the value the entries' sums are measured from (for usage,
    the meter reading just before the first entry; for cost, 0). With no
    earlier statistics (`prior` is None) the running total starts at 0
    there. Otherwise it continues from the existing total, so entries an
    earlier run imported keep the same values when re-imported -- and an
    install whose history starts inside this import window (like the one in
    the report) gets rebased from 0 on its next run, which fixes it.
    """
    first_start = datetime.fromisoformat(entries[0]["start"])
    if prior is None:
        offset = -baseline
        log.info(
            "No earlier %s statistics in Home Assistant -- starting the "
            "running total at 0 on %s", statistic_id, first_start.date(),
        )
    else:
        prior_start, prior_sum = prior
        offset = prior_sum - baseline
        expected_day = (first_start - timedelta(days=1)).date()
        prior_day = prior_start.astimezone(tz).date()
        if prior_day != expected_day:
            # The previous entry isn't the day right before this window, so
            # whatever happened between the two isn't in any imported entry.
            log.warning(
                "The last existing %s entry is from %s, not %s -- the days "
                "in between won't show in Home Assistant. Raise cycles_back "
                "for one run so the import covers that gap.",
                statistic_id, prior_day, expected_day,
            )
    for entry in entries:
        entry["sum"] = round(entry["sum"] + offset, decimals)


async def import_statistic(ha, metadata, entries, baseline, tz, decimals):
    if not entries:
        return
    first_start = datetime.fromisoformat(entries[0]["start"])
    prior = await _last_sum_before(ha, metadata["statistic_id"], first_start)
    _rebase_sums(entries, metadata["statistic_id"], baseline, prior, tz, decimals)
    await ha.call({
        "type": "recorder/import_statistics",
        "metadata": {"has_sum": True, "source": "centerpoint_gas", "mean_type": 0, **metadata},
        "stats": entries,
    })
    log.info(
        "Imported %d %s entries (%s .. %s)",
        len(entries), metadata["statistic_id"], entries[0]["start"], entries[-1]["start"],
    )


USAGE_METADATA = {
    "statistic_id": STATISTIC_ID,
    "name": "CenterPoint Gas Usage (CCF)",
    "unit_of_measurement": "CCF",
    "unit_class": "volume",
}
COST_METADATA = {
    "statistic_id": COST_STATISTIC_ID,
    "name": "CenterPoint Gas Cost",
    "unit_of_measurement": COST_CURRENCY,
    "unit_class": None,
}


# ─── Entry point ───────────────────────────────────────────────────────────────

async def main():
    raw_rows = await scrape_gas_usage()
    billing_rows = parse_billing_rows(raw_rows)
    if not billing_rows:
        log.warning("No billing-history rows parsed, nothing to import")
        return

    # The table has no pagination and shows at most 24 rows already sorted
    # newest-first. Keep one extra row before the CYCLES_BACK window so the
    # oldest cycle we care about still has a real prior reading to spread
    # its days against -- otherwise it would fall back to a single-day
    # spike for lack of an anchor, same as the very first row always does.
    billing_rows = sorted(billing_rows, key=lambda r: r["date"])
    windowed_rows = billing_rows[-(CYCLES_BACK + 1):]
    has_anchor_row = len(windowed_rows) > CYCLES_BACK

    try:
        if not SUPERVISOR_TOKEN:
            raise RuntimeError("SUPERVISOR_TOKEN not set -- is 'homeassistant_api: true' configured?")
        ha_config = await get_ha_config()
        tz = ZoneInfo(ha_config["time_zone"])
        entries = compute_statistics_entries(windowed_rows, tz)
        if has_anchor_row:
            # Drop the leading anchor row's own single-day entry -- it only
            # exists to give the oldest cycle we care about a real prior
            # reading to spread against, not something we want to submit.
            entries = entries[1:]
            baseline_reading = windowed_rows[0]["meter_reading"]
        else:
            # The oldest row is submitted as a single-day entry carrying its
            # whole cycle's usage, so the meter stood that much lower before.
            baseline_reading = windowed_rows[0]["meter_reading"] - windowed_rows[0]["ccf"]
        cost_entries = compute_cost_entries(windowed_rows, tz, has_anchor_row)

        async with _ha_websocket() as ha:
            await import_statistic(ha, USAGE_METADATA, entries, baseline_reading, tz, 3)
            if cost_entries:
                # A cost problem must never cost the usage import, which has
                # already succeeded at this point.
                try:
                    await import_statistic(ha, COST_METADATA, cost_entries, 0.0, tz, 4)
                except Exception:
                    log.exception("Cost statistic import failed -- will retry next run")
                ha_currency = ha_config.get("currency")
                if ha_currency and ha_currency != COST_CURRENCY:
                    log.warning(
                        "Home Assistant's currency is %s, but CenterPoint bills "
                        "in %s -- the Energy Dashboard only offers cost "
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
