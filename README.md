# Flight Radar

A macOS menu bar app that displays nearby aircraft on a real-time radar using ADS-B data from the OpenSky Network.

## Features

- Circular radar popup anchored to the menu bar icon
- Real-time aircraft positions refreshed every 30 seconds
- Rotating sweep animation synced to the refresh rate
- Range slider (5–75 mi) with scroll-to-adjust
- Hover info card: aircraft model, airline, origin → destination, altitude, speed
- Click a plane to tag it red and show its trail permanently
- Fading position trails (up to 5 past positions)
- Airport markers for large and medium airports in range
- Multi-monitor support

## Requirements

- macOS
- [Anaconda](https://www.anaconda.com/) Python (the system `python3` does not include PyQt6)
- An [OpenSky Network](https://opensky-network.org) account (free)

## Setup

### 1. Clone the repo

```bash
git clone <repo-url>
cd hunkwise-test
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Get OpenSky credentials

1. Register a free account at [opensky-network.org](https://opensky-network.org/index.php?option=com_users&view=registration)
2. Verify your email
3. Log in → go to **Account Settings** → **API Client Credentials**
4. Generate a client and download the `credentials.json`

### 4. Create your `.env` file

```bash
cp .env.example .env
```

Then fill in your values:

```ini
OPENSKY_CLIENT_ID=your-email@example.com-api-client
OPENSKY_CLIENT_SECRET=your-client-secret

RADAR_LAT=37.2663856
RADAR_LON=-122.0321693
RADAR_CITY=Saratoga
```

Set `RADAR_LAT` / `RADAR_LON` to your location and `RADAR_CITY` to whatever label you want shown in the status bar.

### 5. Run

```bash
QT_QPA_PLATFORM_PLUGIN_PATH=/Users/$(whoami)/anaconda3/lib/python3.11/site-packages/PyQt6/Qt6/plugins/platforms python radar_app.py
```

The ✈ icon will appear in your menu bar. Click it to open the radar.

## Usage

| Action | Effect |
|---|---|
| Click menu bar icon | Open / close radar |
| Hover over a plane | Show info card with flight details |
| Click a plane | Tag it red (click again to untag) |
| Scroll on radar | Adjust radius (5–75 mi) |
| Drag the slider | Adjust radius |
| Right-click menu bar icon | Quit |

## Notes

- The app keeps fetching data in the background even when the radar is closed
- Aircraft stationary between refreshes are removed (assumed stale ADS-B echoes)
- Aircraft under 10 knots are filtered out (ground vehicles / noise)
- The OpenSky free tier provides 4,000 API credits/day; at 30s refresh this app uses ~2,900/day
