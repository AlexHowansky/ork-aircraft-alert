#!/usr/bin/env python3
"""Alert you when a low-flying aircraft passes nearby, by Pushover and/or Alexa.

Data: adsb.fi open data API (https://adsb.fi; default) or adsb.lol, aircraft/route details
from adsbdb.com.
Notifiers: Pushover (phone) and Voice Monkey (Alexa speaks the alert); each is enabled by
setting its env vars. Standard library only. Config comes from environment variables or a
.env file next to this script.
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

SOURCES = {
    "adsbfi": {
        "name": "adsb.fi",
        "url": "https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{radius}",
        "map": "https://globe.adsb.fi/?icao={hex}",
    },
    "adsblol": {
        "name": "adsb.lol",
        "url": "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}",
        "map": "https://globe.adsb.lol/?icao={hex}",
    },
}
ADSBLOL_DAILY = {False: 500, True: 1000}  # requests/day per IP: without / with a free key
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
VOICEMONKEY_URL = "https://api-v3.voicemonkey.io/announce"
ADSBDB_URL = "https://api.adsbdb.com/v0/{kind}/{key}"
USER_AGENT = "aircraft-alert/1.0"
DEFAULT_ALERT_LOG = "alerts.jsonl"

OK, SKIPPED, FAILED = "ok", "skipped", "failed"


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def load_dotenv(path):
    """Minimal .env loader: KEY=VALUE lines; real env vars take precedence."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def load_config():
    def num(name, default=None, cast=float):
        raw = os.environ.get(name)
        if raw in (None, ""):
            if default is None:
                sys.exit(f"Missing required setting {name} (set it in .env or the environment)")
            return default
        try:
            return cast(raw)
        except ValueError:
            sys.exit(f"Setting {name} must be a number, got {raw!r}")

    def pair(name_a, name_b):
        """Both set -> (a, b); neither -> None; only one -> exit naming the missing one."""
        a, b = os.environ.get(name_a, "").strip(), os.environ.get(name_b, "").strip()
        if a and b:
            return a, b
        if a or b:
            sys.exit(f"{name_a if not a else name_b} must also be set "
                     f"(set both {name_a} and {name_b}, or neither)")
        return None

    source = os.environ.get("DATA_SOURCE", "adsbfi").strip().lower().replace(".", "") or "adsbfi"
    if source not in SOURCES:
        sys.exit(f"DATA_SOURCE must be one of: adsbfi (adsb.fi), adsblol (adsb.lol); got {source!r}")

    quiet = parse_quiet_hours(os.environ.get("QUIET_HOURS", ""))

    pushover = pair("PUSHOVER_TOKEN", "PUSHOVER_USER")
    vm = pair("VOICEMONKEY_TOKEN", "VOICEMONKEY_DEVICE")
    # Unset -> default file; set but blank -> no alert log. Relative paths are next to this script.
    alert_log = os.environ.get("ALERT_LOG", DEFAULT_ALERT_LOG).strip()
    return {
        "lat": num("HOME_LAT"),
        "lon": num("HOME_LON"),
        "elev_ft": num("HOME_ELEV_FT", 0.0),
        "radius_nm": num("RADIUS_NM", 3.0),
        "max_agl_ft": num("MAX_AGL_FT", 5000.0),
        "poll_s": num("POLL_SECONDS", 15.0),
        "cooldown_s": num("COOLDOWN_MIN", 30.0) * 60,
        "quiet": quiet,
        "alert_log": Path(__file__).resolve().parent / Path(alert_log).expanduser() if alert_log else None,
        "source": SOURCES[source],
        "source_id": source,
        "adsblol_key": os.environ.get("ADSBLOL_API_KEY", "").strip(),
        "pushover": {"token": pushover[0], "user": pushover[1]} if pushover else None,
        "voicemonkey": {
            "token": vm[0],
            "devices": [d.strip() for d in vm[1].split(",") if d.strip()],
            "voice": os.environ.get("VOICEMONKEY_VOICE", "").strip(),
        } if vm else None,
    }


def parse_quiet_hours(raw):
    """"22:00-10:00" -> (1320, 600) in minutes after local midnight; "" -> None. May wrap midnight."""
    raw = raw.strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", raw)
    if m:
        sh, sm, eh, em = map(int, m.groups())
        if sh < 24 and eh < 24 and sm < 60 and em < 60 and (sh, sm) != (eh, em):
            return sh * 60 + sm, eh * 60 + em
    sys.exit(f"QUIET_HOURS must look like 22:00-10:00 (local time, start-end, may cross midnight); got {raw!r}")


def _minute_of_day(now):
    return now.hour * 60 + now.minute + now.second / 60


def in_quiet_hours(cfg, now):
    if not cfg["quiet"]:
        return False
    start, end = cfg["quiet"]
    t = _minute_of_day(now)
    return start <= t < end if start < end else (t >= start or t < end)


def seconds_until_active(cfg, now):
    """Seconds from `now` until the quiet window ends (0 if not in quiet hours)."""
    if not in_quiet_hours(cfg, now):
        return 0.0
    return ((cfg["quiet"][1] - _minute_of_day(now)) % 1440) * 60


def active_seconds_per_day(cfg):
    if not cfg["quiet"]:
        return 86400
    start, end = cfg["quiet"]
    return 86400 - ((end - start) % 1440) * 60


def fmt_quiet(cfg):
    (start, end) = cfg["quiet"]
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"


def distance_bearing(lat1, lon1, lat2, lon2):
    """Great-circle distance (nautical miles) and initial bearing (degrees) from point 1 to 2."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    dist_nm = 2 * 3440.065 * math.asin(math.sqrt(a))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    bearing = (math.degrees(math.atan2(y, x)) + 360) % 360
    return dist_nm, bearing


class RateLimited(Exception):
    """The data source returned 429; wait `wait_s` seconds before asking again."""

    def __init__(self, wait_s):
        super().__init__(f"rate limited, retry in {wait_s:.0f}s")
        self.wait_s = wait_s


def fetch_aircraft(cfg):
    # The APIs take an integer radius (max 250 nm); round up and filter precisely ourselves.
    radius = min(250, max(1, math.ceil(cfg["radius_nm"])))
    src = cfg["source"]
    url = src["url"].format(lat=cfg["lat"], lon=cfg["lon"], radius=radius)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if cfg["source_id"] == "adsblol" and cfg["adsblol_key"]:
        headers["x-api-key"] = cfg["adsblol_key"]
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
            remaining = resp.headers.get("x-ratelimit-remaining")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                wait_s = float(e.headers.get("Retry-After", 60))
            except (TypeError, ValueError):
                wait_s = 60.0
            raise RateLimited(max(wait_s, 1.0)) from e
        raise
    if remaining is not None and remaining.strip().isdigit() and int(remaining) < 50:
        log(f"{src['name']}: only {remaining} requests left in the current quota window")
    return data.get("ac") or []


def matching_aircraft(cfg, aircraft):
    """Yield (aircraft, agl_ft, dist_nm, bearing) for low aircraft inside the radius."""
    for ac in aircraft:
        alt = ac.get("alt_baro")
        if not isinstance(alt, (int, float)):  # missing or "ground"
            continue
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None:
            continue
        agl = alt - cfg["elev_ft"]
        if agl > cfg["max_agl_ft"]:
            continue
        dist, brg = distance_bearing(cfg["lat"], cfg["lon"], lat, lon)
        if dist > cfg["radius_nm"]:
            continue
        yield ac, agl, dist, brg


_adsbdb_cache = {}


def adsbdb(kind, key):
    """Look up 'aircraft' (by hex) or 'callsign' (route) on adsbdb.com. Returns a dict or None.

    Results, including misses, are cached for the life of the process. Network errors aren't
    cached, so they're retried on the next alert.
    """
    if not key:
        return None
    cache_key = (kind, key.upper())
    if cache_key in _adsbdb_cache:
        return _adsbdb_cache[cache_key]
    url = ADSBDB_URL.format(kind=kind, key=urllib.parse.quote(key))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp).get("response")
    except urllib.error.HTTPError as e:
        data = None
        if e.code != 404:  # 404 = unknown aircraft/callsign; anything else may be transient
            log(f"adsbdb {kind} lookup failed for {key}: HTTP {e.code}")
            return None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
        log(f"adsbdb {kind} lookup failed for {key}: {e}")
        return None
    result = data.get("aircraft" if kind == "aircraft" else "flightroute") if isinstance(data, dict) else None
    _adsbdb_cache[cache_key] = result
    return result


def airport_label(airport):
    """e.g. "[EWR] New York": code plus city, falling back to the airport's own name."""
    airport = airport or {}
    code = airport.get("iata_code") or airport.get("icao_code") or "?"
    place = airport.get("municipality") or airport.get("name")
    return f"[{code}] {place}" if place else f"[{code}]"


def airport_record(airport):
    """Airport fields for the alert log."""
    airport = airport or {}
    return {"iata": airport.get("iata_code") or None, "icao": airport.get("icao_code") or None,
            "name": airport.get("name") or None, "city": airport.get("municipality") or None}


def route_plausible(route, lat, lon):
    """Reject stale/wrong routes: the plane should be roughly on the way from origin to destination."""
    try:
        o, d = route["origin"], route["destination"]
        direct, _ = distance_bearing(o["latitude"], o["longitude"], d["latitude"], d["longitude"])
        via = (distance_bearing(o["latitude"], o["longitude"], lat, lon)[0]
               + distance_bearing(lat, lon, d["latitude"], d["longitude"])[0])
    except (KeyError, TypeError):
        return True  # can't check; show it
    return via <= direct * 1.25 + 50


def spell(text):
    """SSML that makes Alexa read text letter by letter / digit by digit ("N38BL" -> "N 3 8 B L")."""
    return f'<say-as interpret-as="characters">{xml_escape(text)}</say-as>'


def describe(ac, agl, dist, brg, map_url=SOURCES["adsbfi"]["map"]):
    """Return (title, display line, map url, SSML speech, alert log fields) for an aircraft."""
    callsign = (ac.get("flight") or "").strip()
    reg = (ac.get("r") or "").strip()
    hexid = ac.get("hex", "?")
    name = callsign or reg or hexid.upper()
    title = f"✈ {name}"

    # Full aircraft type name, e.g. "Embraer EMB-170 SE"; fall back to the live feed's
    # description (adsb.fi only), then the ICAO code ("E170").
    info = adsbdb("aircraft", hexid.lstrip("~")) or {}
    full_type = " ".join(p for p in (info.get("manufacturer"), info.get("type")) if p)
    icao_type = (ac.get("t") or "").strip()
    desc = (ac.get("desc") or "").strip()
    actype = full_type or desc or icao_type or "unknown type"

    route = adsbdb("callsign", callsign) if callsign and callsign != reg else None
    route_ok = bool(route) and route_plausible(route, ac["lat"], ac["lon"])
    alt = ac.get("alt_baro")
    gs = ac.get("gs")

    parts = [actype]
    if isinstance(alt, (int, float)):
        parts.append(f"{alt:,.0f} ft")
    if isinstance(gs, (int, float)):
        parts.append(f"{gs:.0f} kt")
    if route_ok:
        parts.append(f"{airport_label(route.get('origin'))} > {airport_label(route.get('destination'))}")

    # Speech: "Aircraft alert. British Airways 7NY, Boeing 777, 1500 feet, 131 knots, from London to New York."
    airline = (route or {}).get("airline") or {}
    prefix = airline.get("icao") or ""
    if airline.get("name") and prefix and callsign.upper().startswith(prefix.upper()) and len(callsign) > len(prefix):
        who = f"{xml_escape(airline['name'])} {spell(callsign[len(prefix):])}"
    else:
        who = spell(name)
    model = (info.get("type") or "").split()
    spoken_type = " ".join(p for p in (info.get("manufacturer"), model[0] if model else None) if p)
    speech = [who, xml_escape(spoken_type or desc or icao_type or "unknown aircraft")]
    if isinstance(alt, (int, float)):
        speech.append(f"{max(100, round(alt / 100) * 100)} feet")
    if isinstance(gs, (int, float)):
        speech.append(f"{gs:.0f} knots")
    if route_ok:
        def city(ap):
            ap = ap or {}
            return xml_escape((ap.get("municipality") or ap.get("name") or "unknown").replace("/", ", "))
        speech.append(f"from {city(route.get('origin'))} to {city(route.get('destination'))}")

    url = map_url.format(hex=hexid)
    record = {
        "hex": hexid,
        "callsign": callsign or None,
        "registration": reg or info.get("registration") or None,
        "type_code": icao_type or info.get("icao_type") or None,
        "manufacturer": info.get("manufacturer") or None,
        "model": info.get("type") or None,
        "owner": info.get("registered_owner") or None,
        "airline": airline.get("name") or None,
        "origin": airport_record(route.get("origin")) if route_ok else None,
        "destination": airport_record(route.get("destination")) if route_ok else None,
        "lat": ac["lat"],
        "lon": ac["lon"],
        "alt_baro_ft": alt,
        "agl_ft": round(agl),
        "ground_speed_kt": gs,
        "track_deg": ac.get("track"),
        "vertical_rate_fpm": ac.get("baro_rate"),
        "squawk": ac.get("squawk"),
        "distance_nm": round(dist, 2),
        "bearing_deg": round(brg) % 360,
        "url": url,
    }
    return title, " | ".join(parts), url, "Aircraft alert. " + ", ".join(speech) + ".", record


def send_pushover(cfg, title, message, url=None):
    po = cfg["pushover"]
    fields = {"token": po["token"], "user": po["user"], "title": title, "message": message}
    if url:
        fields["url"] = url
        fields["url_title"] = "Open live map"
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(PUSHOVER_URL, data=body, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise RuntimeError(f"Pushover rejected the message ({e.code}): {detail}") from e


class AlexaPaused(Exception):
    """Voice Monkey is throttled or out of monthly quota; announcements are paused."""


_vm_paused_until = 0.0  # epoch seconds


def _parse_until(value, fallback_s):
    """Turn an ISO timestamp from Voice Monkey into epoch seconds; fall back to now + fallback_s."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time() + fallback_s


def announce(cfg, speech):
    """Have Alexa speak `speech` (SSML allowed) via Voice Monkey."""
    global _vm_paused_until
    if time.time() < _vm_paused_until:
        raise AlexaPaused()
    vm = cfg["voicemonkey"]
    payload = {"token": vm["token"], "device": vm["devices"][0] if len(vm["devices"]) == 1 else vm["devices"],
               "speech": speech}
    if vm["voice"]:
        payload["voice"] = vm["voice"]
    req = urllib.request.Request(VOICEMONKEY_URL, data=json.dumps(payload).encode(),
                                 headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.load(resp)
        if not (isinstance(data, dict) and data.get("success")):
            raise RuntimeError(f"Voice Monkey didn't confirm the announcement: {data}")
        return
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read().decode(errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"error": raw.strip()}
        code = str(body.get("error", "")) if isinstance(body, dict) else raw

    if code == "MONTHLY_QUOTA_EXCEEDED":
        _vm_paused_until = _parse_until(body.get("periodEnd"), 24 * 3600)
        raise RuntimeError("Voice Monkey monthly quota used up; Alexa announcements paused until "
                           f"{datetime.fromtimestamp(_vm_paused_until):%Y-%m-%d %H:%M}")
    if code.startswith("THROTTLED"):
        until = body.get("lockoutUntil") or code.partition(":")[2]
        _vm_paused_until = _parse_until(until, 60)
        raise RuntimeError("Voice Monkey is throttling requests; Alexa announcements paused until "
                           f"{datetime.fromtimestamp(_vm_paused_until):%H:%M:%S}")
    if code in ("INVALID_TOKEN", "UNAUTHORIZED", "USER_NOT_FOUND"):
        raise ConfigError(f"Voice Monkey rejected the token ({code}). Check VOICEMONKEY_TOKEN "
                          "against app.voicemonkey.io/tokens.")
    if code in ("DEVICE_NOT_FOUND", "MISSING_DEVICE"):
        raise ConfigError(f"Voice Monkey doesn't know that Speaker ({code}). Check VOICEMONKEY_DEVICE "
                          "against your Speakers at app.voicemonkey.io.")
    raise RuntimeError(f"Voice Monkey error ({status}): {code or raw}")


class ConfigError(Exception):
    """A notifier is misconfigured (bad token/device); it is disabled for the rest of the run."""


def notifiers(cfg):
    names = []
    if cfg["pushover"]:
        names.append("Pushover")
    if cfg["voicemonkey"]:
        names.append("Alexa")
    return names


def notify(cfg, title, message, url, speech):
    """Send to every enabled notifier. Returns {name: OK | SKIPPED | FAILED}."""
    results = {}
    if cfg["pushover"]:
        try:
            send_pushover(cfg, title, message, url)
            results["Pushover"] = OK
        except (urllib.error.URLError, RuntimeError, TimeoutError, OSError) as e:
            log(f"Pushover error: {e}")
            results["Pushover"] = FAILED
    if cfg["voicemonkey"]:
        try:
            announce(cfg, speech)
            results["Alexa"] = OK
        except AlexaPaused:
            results["Alexa"] = SKIPPED
        except ConfigError as e:
            log(f"Alexa disabled: {e}")
            cfg["voicemonkey"] = None
            results["Alexa"] = FAILED
            if not notifiers(cfg):
                sys.exit("No working notifiers left; fix the settings above and restart.")
        except (urllib.error.URLError, RuntimeError, TimeoutError, OSError) as e:
            log(f"Alexa error: {e}")
            results["Alexa"] = FAILED
    return results


def strip_ssml(speech):
    return re.sub(r"<[^>]+>", "", speech)


def write_alert_log(cfg, when, record, results):
    """Append one alert to the alert log as a line of JSON.

    A write failure is only reported: it must not stop alerting or cause a repeat alert.
    """
    if not cfg["alert_log"]:
        return
    entry = {"time": datetime.fromtimestamp(when).astimezone().isoformat(timespec="seconds"),
             **record, "source": cfg["source_id"], "notifications": results}
    try:
        with open(cfg["alert_log"], "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        log(f"Couldn't write alert log: {e}")


def poll_once(cfg, alerted, dry_run):
    now = time.time()
    for key in [k for k, t in alerted.items() if now - t > cfg["cooldown_s"]]:
        del alerted[key]

    aircraft = fetch_aircraft(cfg)
    matches = list(matching_aircraft(cfg, aircraft))
    log(f"{len(aircraft)} aircraft in query area, {len(matches)} low and within {cfg['radius_nm']} nm")
    for ac, agl, dist, brg in sorted(matches, key=lambda m: m[2]):
        hexid = ac.get("hex", "")
        if hexid in alerted:
            continue
        title, message, url, speech, record = describe(ac, agl, dist, brg, cfg["source"]["map"])
        log(f"{'[dry-run] ' if dry_run else ''}{title} | {message}")
        if dry_run:
            log(f"    spoken: {strip_ssml(speech)}")
        else:
            results = notify(cfg, title, message, url, speech)
            # Retry next poll only if nothing was delivered and something actually failed
            # (a paused Alexa alone shouldn't queue up a backlog of announcements).
            if OK not in results.values() and FAILED in results.values():
                continue
            write_alert_log(cfg, time.time(), record, results)
        alerted[hexid] = now


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print matches; don't send anything")
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    ap.add_argument("--test", "--test-push", dest="test", action="store_true",
                    help="send a test alert to every enabled notifier and exit")
    ap.add_argument("--env", type=Path, default=Path(__file__).with_name(".env"), help="path to .env file")
    args = ap.parse_args()

    load_dotenv(args.env)
    cfg = load_config()
    enabled = notifiers(cfg)
    if not enabled and not args.dry_run:
        sys.exit("No notifiers configured. Set PUSHOVER_TOKEN + PUSHOVER_USER (phone) and/or "
                 "VOICEMONKEY_TOKEN + VOICEMONKEY_DEVICE (Alexa) in .env, or use --dry-run.")

    if args.test:
        results = notify(cfg, "✈ aircraft-alert test", "Notifications are working.", None,
                         "Aircraft alert test. Announcements are working.")
        for name, result in results.items():
            log(f"{name}: {'test sent' if result == OK else result}")
        sys.exit(0 if all(r == OK for r in results.values()) else 1)

    if cfg["source_id"] == "adsblol":
        daily = ADSBLOL_DAILY[bool(cfg["adsblol_key"])]
        active_s = active_seconds_per_day(cfg)
        if active_s / cfg["poll_s"] > daily:
            hours = f" over {active_s / 3600:g} active hours (quiet {fmt_quiet(cfg)})" if cfg["quiet"] else ""
            log(f"WARNING: polling every {cfg['poll_s']:.0f}s is ~{active_s / cfg['poll_s']:,.0f} requests/day{hours}, "
                f"but adsb.lol allows {daily}/day {'with a free key' if cfg['adsblol_key'] else 'without a key'}. "
                f"Set POLL_SECONDS to at least {math.ceil(active_s / daily)}, or use DATA_SOURCE=adsbfi.")
    log(f"Data source: {cfg['source']['name']}")
    log(f"Watching {cfg['radius_nm']} nm around {cfg['lat']}, {cfg['lon']} for aircraft "
        f"below {cfg['max_agl_ft']:.0f} ft AGL (poll every {cfg['poll_s']:.0f}s); "
        f"notifiers: {', '.join(enabled) or 'none (dry run)'}")
    if cfg["quiet"]:
        log(f"Quiet hours: {fmt_quiet(cfg)} local time (no polling or alerts)")
    if cfg["alert_log"] and not args.dry_run:
        log(f"Alert log: {cfg['alert_log']}")
    alerted = {}
    backoff = cfg["poll_s"]
    while True:
        wait = seconds_until_active(cfg, datetime.now())
        if wait > 0:
            resume = datetime.fromtimestamp(time.time() + wait)
            log(f"Quiet hours until {resume:%H:%M}, not polling")
            if args.once:
                return
            # Sleep in chunks of at most 10 minutes so DST and clock changes are picked up.
            while (wait := seconds_until_active(cfg, datetime.now())) > 0:
                time.sleep(min(wait + 1, 600))
            log("Quiet hours over, resuming")
        try:
            poll_once(cfg, alerted, args.dry_run)
            backoff = cfg["poll_s"]
        except RateLimited as e:
            resume = datetime.fromtimestamp(time.time() + e.wait_s)
            log(f"Rate limited by {cfg['source']['name']}, resuming at {resume:%Y-%m-%d %H:%M}")
            if args.once:
                sys.exit(1)
            time.sleep(e.wait_s)
            continue
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
            log(f"Fetch error: {e}")
            backoff = min(backoff * 2, 300)
            if args.once:
                sys.exit(1)
        if args.once:
            return
        time.sleep(backoff)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
