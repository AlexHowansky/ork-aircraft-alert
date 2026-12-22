# aircraft-alert

Alerts you when a low-flying aircraft passes near you, as a Pushover notification on your phone, an Alexa announcement, or both. Live positions come from the free [adsb.fi](https://adsb.fi) open data API by default (adsb.lol is optional). This is the same kind of crowdsourced ADS-B data Flightradar24 uses. It needs only Python 3.9+ and no packages.

## Setup
1. `cp aircraft-alert.example.env .env`, then fill in your lat/lon and ground elevation (feet).
2. Set up one or both notifiers (below). Each is on when its settings in `.env` are filled in.
3. `python3 aircraft-alert.py --test`: sends a test to each enabled notifier and reports the result.
4. `python3 aircraft-alert.py --dry-run`: shows what would trigger an alert, and what Alexa would say, without sending anything. Adjust `RADIUS_NM` / `MAX_AGL_FT`.
5. `python3 aircraft-alert.py`: start alerting.

### Pushover (phone)
On pushover.net, copy your **User Key** and create an application to get an **API Token**. Put them in `PUSHOVER_USER` / `PUSHOVER_TOKEN` and install the Pushover app on your phone.

Title: `✈ <callsign>` (registration if there is no callsign). Text: `<aircraft type> | <altitude> | <speed> | [<origin code>] <origin city> > [<dest code>] <dest city>`. Tap it to open the aircraft on the live map at globe.adsb.lol.

### Alexa (Voice Monkey)
Amazon has no official API for making an Echo speak, so this uses the Voice Monkey skill:
1. Enable the **Voice Monkey** skill in the Alexa app (Skills) and link it to your Amazon account.
2. At app.voicemonkey.io/tokens create a token and put it in `VOICEMONKEY_TOKEN`.
3. At app.voicemonkey.io/speakers add a Speaker (e.g. `Living Room Echo`) and put its ID in `VOICEMONKEY_DEVICE`.
4. In the Alexa app, create a Routine. **When:** Smart Home → Voice Monkey → your Speaker. **Action:** Skills → Voice Monkey. **From:** your Echo. Save it.
5. Run `--test`. The Echo should say "Aircraft alert test".

Alexa says e.g. *"British Airways 7NY, Boeing 777, 1500 feet, 131 knots, from London to New York."* For private planes and helicopters she spells out the registration.

**Quota:** the free Voice Monkey plan allows 200 announcements a month (each Echo counts once per alert). Near a busy airport the defaults can use that up in a day. Tighten `RADIUS_NM` / `MAX_AGL_FT`, raise `COOLDOWN_MIN`, or use the paid Hobby plan. When the quota runs out, Alexa pauses until it resets, and Pushover keeps working.

The aircraft type and route come from adsbdb.com. If it doesn't know the aircraft, the type falls back to the description in the adsb.fi feed (adsb.lol doesn't provide one), then to the ICAO type code (e.g. `H60`). When a type or route is unknown, or the route doesn't match where the plane actually is, that part falls back or is left out.

## Data sources and polling
Set `DATA_SOURCE` in `.env`:

| `DATA_SOURCE` | Free limit | Lowest safe `POLL_SECONDS` |
|---|---|---|
| `adsbfi` (default) | 1 request/second, no daily cap | 1 (15–20 recommended) |
| `adsblol` | 500 requests/day per IP | 173 |
| `adsblol` + `ADSBLOL_API_KEY` (free key) | 1,000/day | 87 |

Keep `POLL_SECONDS` at 15–20 with adsb.fi. A plane at 150 kt crosses a 3 nm radius in about 2½ minutes, so slower polling misses planes or catches them late. With keyless adsb.lol, polling has to be at least ~3 minutes apart, which misses many planes. To work out the interval for a daily quota, use: `POLL_SECONDS ≥ active hours × 3600 ÷ daily limit`. Example: 12 quiet hours with a free adsb.lol key gives 12 × 3600 ÷ 1000 = 43.2, so use `POLL_SECONDS=45` (about 960 requests a day). The quota resets at midnight UTC, but a daily schedule spends the same active hours in any 24-hour period, so the reset time doesn't matter. The script warns at startup if your interval and quiet hours would go over adsb.lol's daily quota. If either service returns a rate-limit error (429), the script waits as long as the server asks before trying again.

adsb.fi data is for personal, non-commercial use. Credit: [adsb.fi](https://adsb.fi). Alerts link to the live map of whichever source you use.

## Tuning
- `MAX_AGL_FT` is measured above your ground (`HOME_ELEV_FT`). It uses barometric altitude, so expect a few hundred feet of error.
- Roughly: below 3,000 ft is loud and obvious, and below 5,000 ft is easy to spot. Above 10,000 ft you'll mostly see contrails.
- `QUIET_HOURS=22:00-10:00` (local time, may cross midnight) stops polling and alerts during those hours.
- Near an airport, aircraft on approach will alert constantly. Shrink the radius or lower the ceiling.

## Alert log
Every alert is appended to `alerts.jsonl`, next to the script, as one JSON object per line ([JSON Lines](https://jsonlines.org)). Set `ALERT_LOG` in `.env` to use another path, or set it to nothing (`ALERT_LOG=`) to turn the log off. `--dry-run` and `--test` don't write to it. The file is never trimmed.

| Field | Meaning |
|---|---|
| `time` | When the alert was sent, local time with UTC offset (ISO 8601) |
| `hex`, `callsign`, `registration` | Aircraft identity |
| `type_code`, `manufacturer`, `model`, `owner` | Aircraft details |
| `airline` | Airline name, looked up from the callsign |
| `origin`, `destination` | Objects with `iata`, `icao`, `name`, `city` |
| `lat`, `lon`, `alt_baro_ft`, `agl_ft` | Position; `agl_ft` is height above `HOME_ELEV_FT` |
| `ground_speed_kt`, `track_deg`, `vertical_rate_fpm`, `squawk` | Flight data |
| `distance_nm`, `bearing_deg` | Distance and direction from you |
| `url` | Live map link |
| `source` | `adsbfi` or `adsblol` |
| `notifications` | Result per notifier, e.g. `{"Pushover": "ok", "Alexa": "skipped"}` (`skipped` = Alexa was paused) |

Unknown values are `null`. An alert that no notifier could deliver is retried on the next poll, and is logged once it goes through.

For example, to count alerts by aircraft type:
```sh
jq -r '.type_code // "unknown"' alerts.jsonl | sort | uniq -c | sort -rn
```

## Run continuously

Quick option (also works in WSL):
```sh
nohup python3 /path/to/aircraft-alert.py > ~/aircraft-alert.log 2>&1 &
```

systemd user service (`~/.config/systemd/user/aircraft-alert.service`):
```ini
[Unit]
Description=Low-flying aircraft alerts
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /path/to/aircraft-alert.py
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
```
Then `systemctl --user enable --now aircraft-alert` and `loginctl enable-linger $USER` so it keeps running after logout.
