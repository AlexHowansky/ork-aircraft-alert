# planealert

Sends a Pushover notification to your phone when a low-flying aircraft passes near you. Live positions come from the free adsb.lol ADS-B API, the same kind of crowdsourced data Flightradar24 uses. It needs only Python 3.9+ and no packages.

## Setup
1. On pushover.net, copy your **User Key** and create an application to get an **API Token**. Install the Pushover app on your phone.
2. `cp planealert.example.env .env`, then fill in your lat/lon, ground elevation (feet) and the two Pushover values.
3. `python3 planealert.py --test-push`: your phone should get a test notification.
4. `python3 planealert.py --dry-run`: watch what would trigger an alert, and adjust `RADIUS_NM` / `MAX_AGL_FT`.
5. `python3 planealert.py`: start sending alerts.

Alert title: `✈ <callsign>` (registration if there is no callsign). Alert text: `<aircraft type> | <altitude> | <speed> | [<origin code>] <origin city> > [<dest code>] <dest city>`. The aircraft type and route come from adsbdb.com. When a type or route is unknown, or the route doesn't match where the plane actually is, that part falls back or is left out. Tap a notification to open the aircraft on the live map at globe.adsb.lol.

## Tuning
- `MAX_AGL_FT` is measured above your ground (`HOME_ELEV_FT`). It uses barometric altitude, so expect a few hundred feet of error.
- Roughly: below 3,000 ft is loud and obvious, and below 5,000 ft is easy to spot. Above 10,000 ft you'll mostly see contrails.
- Near an airport, aircraft on approach will alert constantly. Shrink the radius or lower the ceiling.

## Run continuously

Quick option (also works in WSL):
```sh
nohup python3 /path/to/planealert.py > ~/planealert.log 2>&1 &
```

systemd user service (`~/.config/systemd/user/planealert.service`):
```ini
[Unit]
Description=Low-flying aircraft alerts
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /path/to/planealert.py
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
```
Then `systemctl --user enable --now planealert` and `loginctl enable-linger $USER` so it keeps running after logout.
