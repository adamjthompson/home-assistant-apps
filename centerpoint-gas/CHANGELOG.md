# Changelog

## 0.5.0

- New **CenterPoint Gas Cost** statistic (`centerpoint_gas:billed_cost`, USD) for Energy Dashboard cost tracking (GitHub issue #5). It's built from the billing table's Charges column, the real billed amount for each cycle, spread across the cycle's days the same way usage is, so rate changes, taxes and fees are included without configuring a price. Select it with **Cost tracking → Use an entity tracking the total costs**. Home Assistant doesn't offer static or entity prices for imported statistics.
- New `cost_include_basic_charge` option (default on; `COST_INCLUDE_BASIC_CHARGE` for Docker). Turn it off to leave the fixed monthly basic charge out of the cost statistic.
- Unlike a community fork's fixed `cost_per_ccf` estimate, this uses a separate statistic ID and continues its own running total from 0 (the 0.4.16 fix), so it doesn't show a huge first bar.

## 0.4.16

- Fixed a huge first bar in the Energy Dashboard (GitHub issue #4). The statistic's running total was the absolute meter reading, and Home Assistant counts a statistic's first value in full, so the first imported day showed the meter's entire reading (e.g. 1,346 CCF) as usage and the dashboard total equalled the latest meter reading. Each run now continues from the total Home Assistant already has (starting at 0 on a first import). Installs whose first import is inside the current `cycles_back` window are fixed by the next run; older installs keep their existing values, see the README for a one-time fix.
- Logs a warning if the last imported day is older than the import window, since usage in that gap won't show; raising `cycles_back` for one run fills it.
- README: explains why monthly bars don't match the billing table row for row.

## 0.4.15

- Fixed Authorized User logins failing with "Could not find the 'View Usage' link". After login, the app reloaded the site root, which for an Authorized User shows a welcome page with no account selected. The app now stays on the account summary that login lands on. When a later run starts on that welcome page, it opens the account summary saved from the last successful run (`/data/centerpoint_account_url.txt`), or picks the account from **Account(s)**.
- "View Usage" now clicks the gas card's button specifically, so an account with both electric and gas service opens gas usage.

## 0.4.14

- Home Assistant now downloads a prebuilt image instead of building the app (including Chromium) on your device, so installs and updates are much faster. No configuration changes.

## 0.4.13

- Bug fixes for login issues. 

## 0.4.6

- New optional `delete_2fa_email` config option (default `false`): moves the verification-code email to Gmail's Trash once its code has actually been used. "Used" is defined as the existing post-submit wait succeeding rather than merely having read the code out of the inbox, so a failed or rejected submission still leaves the email available for the retry path to re-read. 
- Fixed a latent bug surfaced by the above: `_search_gmail_for_code`'s early "no messages at all" return path still returned a bare `None` after the function started returning a `(code, message_id)` pair, which would have raised a `TypeError` on unpack the first time an IMAP search came back empty.


## 0.4.3

- Cherry-picked two fixes from a community fork (RedNetBaron/home-assistant-apps), skipping that fork's cost-tracking feature for now: (1) `_B2C_REDIRECT_URI` simplified from `.../myaccounts/Index` to the bare `myaccount.centerpointenergy.com` domain root -- very likely why every run all session has logged a harmless-but-noisy `HTTP 404` warning on that specific sub-path. (2) Added `_page_is_blank`, checked alongside `_needs_login`: a reused session that's expired server-side may render a totally blank account-home page instead of redirecting to login, which `_needs_login` alone wouldn't catch -- a plausible (not yet directly observed) explanation for the same "couldn't find View Usage link" failure mode this add-on has hit for other reasons already. Low-risk hedge, adopted as a precaution.