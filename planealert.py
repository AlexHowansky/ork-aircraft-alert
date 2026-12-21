#!/usr/bin/env python3
"""Send a Pushover alert when a low-flying aircraft passes near you.

Data: adsb.lol open ADS-B API (https://api.adsb.lol). Standard library only.
Config comes from environment variables or a .env file next to this script.
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_URL = "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}"
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
MAP_URL = "https://globe.adsb.lol/?icao={hex}"
ADSBDB_URL = "https://api.adsbdb.com/v0/{kind}/{key}"
USER_AGENT = "planealert/1.0"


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

    return {
        "lat": num("HOME_LAT"),
        "lon": num("HOME_LON"),
        "elev_ft": num("HOME_ELEV_FT", 0.0),
        "radius_nm": num("RADIUS_NM", 3.0),
        "max_agl_ft": num("MAX_AGL_FT", 5000.0),
        "poll_s": num("POLL_SECONDS", 15.0),
        "cooldown_s": num("COOLDOWN_MIN", 30.0) * 60,
        "po_token": os.environ.get("PUSHOVER_TOKEN", ""),
        "po_user": os.environ.get("PUSHOVER_USER", ""),
    }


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


def fetch_aircraft(cfg):
    # The API takes an integer radius (max 250 nm); round up and filter precisely ourselves.
    radius = min(250, max(1, math.ceil(cfg["radius_nm"])))
    url = API_URL.format(lat=cfg["lat"], lon=cfg["lon"], radius=radius)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)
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


def describe(ac, agl, dist, brg):
    callsign = (ac.get("flight") or "").strip()
    reg = (ac.get("r") or "").strip()
    hexid = ac.get("hex", "?")
    name = callsign or reg or hexid.upper()
    title = f"✈ {name}"

    # Full aircraft type name, e.g. "Embraer EMB-170 SE"; fall back to the ICAO code ("E170").
    info = adsbdb("aircraft", hexid.lstrip("~")) or {}
    full_type = " ".join(p for p in (info.get("manufacturer"), info.get("type")) if p)
    actype = full_type or (ac.get("t") or "").strip() or "unknown type"

    parts = [actype]
    alt = ac.get("alt_baro")
    if isinstance(alt, (int, float)):
        parts.append(f"{alt:,.0f} ft")
    gs = ac.get("gs")
    if isinstance(gs, (int, float)):
        parts.append(f"{gs:.0f} kt")
    route = adsbdb("callsign", callsign) if callsign and callsign != reg else None
    if route and route_plausible(route, ac["lat"], ac["lon"]):
        parts.append(f"{airport_label(route.get('origin'))} > {airport_label(route.get('destination'))}")
    return title, " | ".join(parts), MAP_URL.format(hex=hexid)


def send_pushover(cfg, title, message, url=None):
    if not cfg["po_token"] or not cfg["po_user"]:
        sys.exit("PUSHOVER_TOKEN and PUSHOVER_USER must be set to send notifications")
    fields = {"token": cfg["po_token"], "user": cfg["po_user"], "title": title, "message": message}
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


def poll_once(cfg, alerted, dry_run):
    now = time.time()
    for key in [k for k, t in alerted.items() if now - t > cfg["cooldown_s"]]:
        del alerted[key]

    aircraft = fetch_aircraft(cfg)
    matches = list(matching_aircraft(cfg, aircraft))
    log(f"{len(aircraft)} aircraft in query area, {len(matches)} low and within {cfg['radius_nm']} nm")
    for ac, agl, dist, brg in sorted(matches, key=lambda m: m[2]):
        hexid = ac.get("hex", "")
        title, message, url = describe(ac, agl, dist, brg)
        if hexid in alerted:
            continue
        log(f"{'[dry-run] ' if dry_run else ''}{title} | {message.replace(chr(10), ' | ')}")
        if not dry_run:
            try:
                send_pushover(cfg, title, message, url)
            except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
                log(f"Pushover error: {e}")
                continue  # not marked as alerted, so it retries next poll
        alerted[hexid] = now


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print matches; don't send notifications")
    ap.add_argument("--once", action="store_true", help="poll once and exit")
    ap.add_argument("--test-push", action="store_true", help="send a test notification and exit")
    ap.add_argument("--env", type=Path, default=Path(__file__).with_name(".env"), help="path to .env file")
    args = ap.parse_args()

    load_dotenv(args.env)
    cfg = load_config()

    if args.test_push:
        send_pushover(cfg, "✈ planealert test", "Notifications are working.")
        log("Test notification sent")
        return

    log(f"Watching {cfg['radius_nm']} nm around {cfg['lat']}, {cfg['lon']} for aircraft "
        f"below {cfg['max_agl_ft']:.0f} ft AGL (poll every {cfg['poll_s']:.0f}s)")
    alerted = {}
    backoff = cfg["poll_s"]
    while True:
        try:
            poll_once(cfg, alerted, args.dry_run)
            backoff = cfg["poll_s"]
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
