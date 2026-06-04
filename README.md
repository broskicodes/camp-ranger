# camp-ranger

Quick California State Parks campsite availability checker.

## Windowed app

```bash
uv run camp-ranger-app
```

The app opens a PyQt window with:

- LA-area parks and sites in the left sidebar.
- Date-range controls across the top.
- Calendar cells that fill from the earliest selected dates forward as data loads.
- Cached ReserveCalifornia grid results in `~/.camp_ranger/camp_ranger.sqlite`.
- Saved searches by selected park/facility/site and date range.
- `Refresh Range` to force-refresh the whole selected range.
- `Refresh Date` to force-refresh one selected arrival date.

Green calendar cells have at least one selected site available for the requested
number of nights. Red cells have no selected sites available after the loaded
data for that date completes.

## CLI

By default it checks Crystal Cove SP (`page_id=644`) from `2026-06-08` through
`2026-12-31` for one-night camping availability and prints a terminal calendar.

```bash
uv run camp-ranger
```

Useful options:

```bash
uv run camp-ranger --nights 2
uv run camp-ranger --start 2026-06-08 --end 2026-12-31
uv run camp-ranger --page-id 662 --park-name "San Elijo SB"
uv run camp-ranger --park-name "South Carlsbad SB"
uv run camp-ranger --campground "Moro"
uv run camp-ranger --daily-only
uv run camp-ranger --show-sites
```

To list existing ReserveCalifornia sites near Los Angeles:

```bash
uv run camp-ranger near-la
uv run camp-ranger near-la --exclude-crystal-cove
uv run camp-ranger near-la --refresh
```

`near-la` lists campsite/unit names grouped by park and campground. It does not
filter by availability.

The script uses the public California State Parks availability page:

```text
https://www.parks.ca.gov/AvailabilityInfo
```

It does not log in, bypass CAPTCHA, or book campsites.

## SMS monitor

`camp-ranger-monitor` is a one-shot command meant to run from cron. By default
it checks the ReserveCalifornia Crystal Cove SP Moro Campground place
(`place_id=635`) from today in Pacific time through `2026-12-31` for one-night
openings.

It stores current availability state in SQLite and only sends SMS alerts for
openings that were not present in the previous successful run. If an opening
disappears and later returns, it can alert again.

Required Twilio environment variables:

```bash
export TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
export TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
export TWILIO_FROM=+15551234567
export ALERT_TO=+15557654321
```

Useful commands:

```bash
uv run camp-ranger-monitor --dry-run
uv run camp-ranger-monitor --test-sms
uv run camp-ranger-monitor --prime-state
uv run camp-ranger-monitor
uv run camp-ranger-monitor --nights 2 --facility "Lower Moro"
uv run camp-ranger-monitor --place-id 709 --park-name "San Elijo SB"
```

For deployment, use a small always-on Linux VPS and cron so the SQLite state is
persistent. A stateless scheduled runner can work, but you would need persistent
storage or an external database to avoid duplicate texts.

```bash
sudo timedatectl set-timezone America/Los_Angeles
sudo mkdir -p /opt/camp_ranger/state
sudo chown -R "$USER":"$USER" /opt/camp_ranger/state
sudo cp deploy/camp-ranger-monitor.env.example /etc/camp-ranger.env
sudo chmod 600 /etc/camp-ranger.env
# edit /etc/camp-ranger.env with real Twilio values
# edit deploy/camp-ranger-monitor.cron if `command -v uv` is not /usr/local/bin/uv
. /etc/camp-ranger.env && cd /opt/camp_ranger && uv run camp-ranger-monitor --prime-state
crontab deploy/camp-ranger-monitor.cron
```

The included cron schedule runs at `7:58`, `8:02`, `12:02`, `16:02`, and
`20:02` Pacific time.
