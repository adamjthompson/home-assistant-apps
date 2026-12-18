# Changelog

## 0.2.3

- Fixed `sensor.ooma_call_feed` staying empty or out of date after Home Assistant restarts until the app was restarted by hand. Home Assistant doesn't keep a state written through its REST API across a restart, and a Core restart doesn't restart this app, so the sensor stayed empty until the next scheduled run. The app now saves the last result to `/data`, checks the sensor every 30 seconds between runs, and writes it again within about 30 seconds of a restart. This doesn't log in to Ooma again. After a host reboot, the app also waits for Home Assistant to finish starting before writing the sensor.

## 0.2.2

- Home Assistant now downloads a prebuilt image instead of building the app on your device, so installs and updates are faster. No configuration changes.

## 0.2.1

- Fixed a real bug found via a live run against a real FlareSolverr instance: the very first `sessions.destroy` call failed with a 500 (no prior `ooma_session` existed yet to destroy), which was treated as fatal and aborted the whole run. The original Node-RED flow never actually checked this step's result at all -- it unconditionally moved on to create a fresh session regardless of what destroy returned. `destroy_session` now matches that tolerant behavior: failures are logged and swallowed rather than raised, since "nothing to destroy yet" is an expected, harmless condition (especially on first run), not a real failure. Also improved `flaresolverr_command` to include the actual response body in its error message on a non-200 status, rather than relying on aiohttp's generic exception text.
- **Confirmed working end-to-end on this same version**, immediately after the fix above: login, call-log fetch, HTML parsing, and the `sensor.ooma_call_feed` update all succeeded against the live site on the very next run (10 calls found).

## 0.2.0

- **Reverted bundling FlareSolverr in this container.** After fixing the 0.1.1 root-user issue, Chromium still failed identically ("cannot connect to chrome... chrome not reachable"). Research found a real, currently-unresolved upstream issue on another community Home Assistant add-on hitting this exact error with no confirmed fix (abandoned as "not planned"), plus inconclusive upstream FlareSolverr threads blaming everything from Windows sandboxing to browser fingerprinting -- nothing that maps cleanly to this container. Rather than keep chasing an unresolved upstream bug, this add-on now depends on a separately-run FlareSolverr instance (new `flaresolverr_url` config option) instead of bundling one -- which also avoids the real risk of anyone who already runs FlareSolverr ending up with two redundant instances. Reverted the Dockerfile/build.yaml back to the standard `ohio-aes`/`centerpoint-gas` HA-base-image + bashio pattern (no more Chromium/Xvfb in this container at all), and the script back to a single-run-per-invocation model (the bash loop in `run.sh` handles repetition, same as the other two add-ons) instead of an internal daemon loop reading `/data/options.json` directly.

## 0.1.1

- Fixed a real bug found via a live run: FlareSolverr's own Chromium failed to start ("cannot connect to chrome... chrome not reachable"), because the Dockerfile's `USER root` was never reverted, so the container ran as root -- FlareSolverr's own Dockerfile deliberately ends as a non-root `flaresolverr` user specifically because Chromium crashes ("*** stack smashing detected ***") as root without additional sandboxing setup it doesn't do. Fixed by keeping `USER root` only for the install/copy steps (chowning what was added to `flaresolverr:flaresolverr`, mirroring FlareSolverr's own Dockerfile pattern exactly) and switching back to `USER flaresolverr` before `CMD`.

## 0.1.0

- Initial version: ported from a working Node-RED flow. Bundles FlareSolverr (MIT licensed) in the same container to get past Ooma's Cloudflare protection, logs in natively (direct HTTP, reusing FlareSolverr's cookies) for the POST login and call-logs fetch, parses the call-log HTML table with the same regex-based approach as the original flow (unit-tested against synthetic data matching that structure), and updates `sensor.ooma_call_feed` directly via Home Assistant's REST API (`homeassistant_api: true`, no MQTT broker needed) -- matching the original template sensor's exact attribute shape and entity ID so an existing dashboard card needs no changes. Running FlareSolverr as a background process alongside this add-on's own script in one container is a novel combination not yet verified against a real build; the call-log parser hasn't been tested against real captured HTML. See the README's "First-run debugging" section.
