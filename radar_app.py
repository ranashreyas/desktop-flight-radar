#!/usr/bin/env python3
"""
Flight Radar — macOS menu bar app
Displays nearby aircraft on a real-time radar using OpenSky Network ADS-B data.
Click the ✈ in your menu bar to open/close the radar.
"""

import sys
import os
import math
import time
import threading
import requests
import csv
import io
from collections import deque
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu, QWidget
from PyQt6.QtCore import Qt, QPointF, QTimer, pyqtSignal, QObject
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPolygonF, QConicalGradient, QPainterPath,
    QFont, QFontMetrics, QIcon, QPixmap, QCursor,
)

REFRESH_SEC  = 30

OPENSKY_CLIENT_ID     = os.environ["OPENSKY_CLIENT_ID"]
OPENSKY_CLIENT_SECRET = os.environ["OPENSKY_CLIENT_SECRET"]
OPENSKY_TOKEN_URL     = (
    "https://auth.opensky-network.org/auth/realms/opensky-network"
    "/protocol/openid-connect/token"
)

SIZE         = 440      # radar canvas width/height
STATUS_H     = 44       # status bar height below radar
SLIDER_H     = 40       # slider strip height between radar and status
ARROW_H      = 13       # upward arrow that anchors popup to menu bar icon
MILES_MIN    = 5
MILES_MAX    = 75
KM_PER_MILE  = 1.60934
DEFAULT_MI   = 50


# ---------------------------------------------------------------------------
# OpenSky OAuth2 token manager
# ---------------------------------------------------------------------------

_token: str | None = None
_token_expiry: float = 0.0
_token_lock = threading.Lock()


def _get_auth_headers() -> dict:
    global _token, _token_expiry
    with _token_lock:
        if _token and time.time() < _token_expiry - 30:
            return {"Authorization": f"Bearer {_token}"}
        try:
            r = requests.post(
                OPENSKY_TOKEN_URL,
                data={
                    "grant_type":    "client_credentials",
                    "client_id":     OPENSKY_CLIENT_ID,
                    "client_secret": OPENSKY_CLIENT_SECRET,
                },
                timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                _token = data["access_token"]
                _token_expiry = time.time() + data.get("expires_in", 1800)
                return {"Authorization": f"Bearer {_token}"}
        except Exception:
            pass
    return {}


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def get_location():
    try:
        data = requests.get("https://ipinfo.io/json", timeout=5).json()
        lat, lon = data["loc"].split(",")
        return float(lat), float(lon), data.get("city", "")
    except Exception:
        return 37.7749, -122.4194, "San Francisco"


def fetch_flights(lat, lon, radius_km):
    delta = radius_km / 111.0
    url = (
        "https://opensky-network.org/api/states/all"
        f"?lamin={lat - delta:.4f}&lomin={lon - delta:.4f}"
        f"&lamax={lat + delta:.4f}&lomax={lon + delta:.4f}"
    )
    try:
        r = requests.get(url, timeout=10, headers=_get_auth_headers())
        if r.status_code == 200:
            return r.json().get("states") or []
    except Exception:
        pass
    return []


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Flight info helpers (all free, no auth)
# ---------------------------------------------------------------------------

def fetch_aircraft_metadata(icao24):
    try:
        r = requests.get(
            f"https://opensky-network.org/api/metadata/aircraft/icao/{icao24.lower()}",
            timeout=6, headers=_get_auth_headers(),
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {}


def fetch_route(callsign):
    try:
        r = requests.get(
            f"https://opensky-network.org/api/routes?callsign={callsign.strip()}",
            timeout=6, headers=_get_auth_headers(),
        )
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {}


def fetch_airport_name(icao):
    try:
        r = requests.get(
            f"https://opensky-network.org/api/airports?icao={icao}",
            timeout=5, headers=_get_auth_headers(),
        )
        if r.status_code == 200:
            d = r.json()
            return d.get("name") or d.get("iata") or icao
    except Exception:
        pass
    return icao


# ---------------------------------------------------------------------------
# Airport database (OurAirports, fetched once at startup)
# ---------------------------------------------------------------------------

_AIRPORT_DB: list | None = None   # None = not yet loaded; [] = loaded but failed


def _load_airport_db(signal_callback):
    """Download OurAirports CSV in a background thread; cache in module global."""
    global _AIRPORT_DB
    if _AIRPORT_DB is not None:
        signal_callback()
        return
    try:
        r = requests.get(
            "https://davidmegginson.github.io/ourairports-data/airports.csv",
            timeout=20,
        )
        reader = csv.DictReader(io.StringIO(r.text))
        db = []
        for row in reader:
            atype = row.get("type", "")
            if atype not in ("large_airport", "medium_airport"):
                continue
            try:
                lat = float(row["latitude_deg"])
                lon = float(row["longitude_deg"])
            except (ValueError, KeyError):
                continue
            iata  = (row.get("iata_code") or "").strip()
            ident = (row.get("ident")     or "").strip()
            name  = (row.get("name")      or "").strip()
            db.append({
                "lat":   lat,
                "lon":   lon,
                "label": iata or ident,
                "name":  name,
                "large": atype == "large_airport",
            })
        _AIRPORT_DB = db
    except Exception:
        _AIRPORT_DB = []
    signal_callback()


# ---------------------------------------------------------------------------
# Background flight fetcher
# ---------------------------------------------------------------------------

class FlightFetcher(QObject):
    updated = pyqtSignal(list)

    def __init__(self, lat, lon):
        super().__init__()
        self.lat = lat
        self.lon = lon
        self.radius_km = MILES_MAX * KM_PER_MILE
        self._active = True

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._active = False

    def _loop(self):
        while self._active:
            flights = fetch_flights(self.lat, self.lon, self.radius_km)
            self.updated.emit(flights)
            time.sleep(REFRESH_SEC)


# ---------------------------------------------------------------------------
# Radar popup widget
# ---------------------------------------------------------------------------

class RadarWidget(QWidget):
    radius_changed = pyqtSignal(float)   # emits km when slider moves
    _info_ready    = pyqtSignal()        # background threads emit this to trigger repaint

    def __init__(self, lat, lon, city, parent=None):
        super().__init__(parent)
        self.lat = lat
        self.lon = lon
        self.city = city
        self._aircraft: dict      = {}  # icao24 -> state list
        self._aircraft_seen: dict = {}  # icao24 -> datetime last returned by API
        self.hovered_icao = None
        self.last_updated = None
        self.arrow_x = SIZE // 2

        self.radius_miles = float(DEFAULT_MI)
        self.radius_km = self.radius_miles * KM_PER_MILE
        self.sweep_angle = 0.0          # degrees clockwise from north
        self._dragging_slider = False

        self._meta_cache: dict       = {}  # icao24  -> metadata dict (or None = pending)
        self._route_cache: dict      = {}  # callsign -> route dict
        self._airport_cache: dict    = {}  # airport ICAO -> display name
        self._aircraft_prev_pos: dict = {} # icao24  -> (lat, lon) from previous refresh
        self._aircraft_trail: dict    = {} # icao24  -> deque of past (lat, lon), oldest first
        self._tagged: set             = set()  # icao24 of watched/tagged aircraft

        self.setFixedSize(SIZE, ARROW_H + SIZE + SLIDER_H + STATUS_H)
        self.setWindowTitle("Flight Radar")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Popup
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)

        self._sweep_timer = QTimer(self)
        self._sweep_timer.timeout.connect(self._tick_sweep)
        self._sweep_timer.start(33)     # ~30 fps; one full rotation per REFRESH_SEC

        self._info_ready.connect(self.update)

        threading.Thread(
            target=_load_airport_db, args=(self._info_ready.emit,), daemon=True
        ).start()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def update_flights(self, states: list):
        now = datetime.now()

        # Update dict with every entry that has a valid ICAO24 and position
        for s in states:
            icao = s[0]
            if icao and s[5] is not None and s[6] is not None:
                new_pos = (s[6], s[5])   # (lat, lon)
                prev_pos = self._aircraft_prev_pos.get(icao)
                self._aircraft_prev_pos[icao] = new_pos

                if prev_pos is not None and new_pos == prev_pos:
                    # Coordinates identical to last refresh — stale transponder echo.
                    # Drop it immediately rather than showing a frozen dot.
                    self._aircraft.pop(icao, None)
                    self._aircraft_seen.pop(icao, None)
                else:
                    if prev_pos is not None:
                        trail = self._aircraft_trail.setdefault(icao, deque(maxlen=5))
                        trail.append(prev_pos)
                    self._aircraft[icao] = s
                    self._aircraft_seen[icao] = now

        # Cull entries absent for more than one full refresh cycle.
        # One grace period (2× REFRESH_SEC) means a single missed response
        # doesn't cause a flicker, but genuinely stale entries disappear promptly.
        cutoff = now.timestamp() - REFRESH_SEC * 2.2
        stale = [icao for icao, t in self._aircraft_seen.items()
                 if t.timestamp() < cutoff]
        for icao in stale:
            self._aircraft.pop(icao, None)
            self._aircraft_seen.pop(icao, None)
            self._aircraft_prev_pos.pop(icao, None)
            self._aircraft_trail.pop(icao, None)
            self._tagged.discard(icao)
            if self.hovered_icao == icao:
                self.hovered_icao = None

        self.last_updated = now
        self.update()

    # ------------------------------------------------------------------
    # Geometry helpers
    # ------------------------------------------------------------------

    def _cx(self):    return SIZE // 2
    def _cy(self):    return SIZE // 2
    def _max_r(self): return self._cx() - 22

    def _to_canvas(self, flat, flon):
        dlat = flat - self.lat
        dlon = (flon - self.lon) * math.cos(math.radians(self.lat))
        scale = self._max_r() / self.radius_km
        px = self._cx() + dlon * 111.0 * scale
        py = self._cy() - dlat * 111.0 * scale
        return px, py

    def _visible_flights(self):
        min_spd_ms = 10 * 0.514444   # 10 knots in m/s
        return [
            s for s in self._aircraft.values()
            if haversine_km(self.lat, self.lon, s[6], s[5]) <= self.radius_km
            and (s[9] is None or s[9] >= min_spd_ms)
        ]

    def _slider_geo(self):
        """Returns (x0, x1, track_width, track_y) in canvas coords."""
        tx0, tx1 = 36, SIZE - 36
        return tx0, tx1, tx1 - tx0, SIZE + SLIDER_H // 2

    def _miles_to_x(self, miles):
        tx0, _, tw, _ = self._slider_geo()
        frac = (miles - MILES_MIN) / (MILES_MAX - MILES_MIN)
        return int(tx0 + frac * tw)

    def _x_to_miles(self, x):
        tx0, _, tw, _ = self._slider_geo()
        frac = (x - tx0) / tw
        return max(float(MILES_MIN), min(float(MILES_MAX),
                                         MILES_MIN + frac * (MILES_MAX - MILES_MIN)))

    # ------------------------------------------------------------------
    # Sweep timer
    # ------------------------------------------------------------------

    def _tick_sweep(self):
        deg_per_frame = 360.0 / (REFRESH_SEC * 1000 / 33)
        self.sweep_angle = (self.sweep_angle + deg_per_frame) % 360.0
        self.update()

    # ------------------------------------------------------------------
    # Painting
    # ------------------------------------------------------------------

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        self._draw_arrow(p)
        p.translate(0, ARROW_H)

        self._draw_background(p)
        self._draw_sweep(p)       # drawn first so rings/planes sit on top
        self._draw_rings(p)
        self._draw_crosshairs(p)
        self._draw_cardinals(p)
        self._draw_center(p)
        self._draw_airports(p)    # airports under trails and planes
        self._draw_trail(p)       # trail under all plane icons
        self._draw_flights(p)
        self._draw_slider(p)
        self._draw_status(p)

    def _draw_arrow(self, p):
        ax = self.arrow_x
        p.setBrush(QBrush(QColor(7, 11, 22, 245)))
        p.setPen(QPen(QColor(0, 180, 90, 80), 1.5))
        p.drawPolygon(QPolygonF([
            QPointF(ax, 0),
            QPointF(ax - 11, ARROW_H),
            QPointF(ax + 11, ARROW_H),
        ]))

    def _draw_trail(self, p):
        # Draw trail for hovered plane (any color) and all tagged planes (always visible)
        candidates = set(self._tagged)
        if self.hovered_icao is not None:
            candidates.add(self.hovered_icao)

        for icao in candidates:
            trail = self._aircraft_trail.get(icao)
            s = self._aircraft.get(icao)
            if not trail or s is None:
                continue

            points = [self._to_canvas(lat, lon) for lat, lon in trail]
            points.append(self._to_canvas(s[6], s[5]))
            n = len(points)

            tagged = icao in self._tagged
            cr, cg, cb = (220, 55, 55) if tagged else (0, 220, 130)
            dr, dg, db = (255, 140, 140) if tagged else (0, 255, 140)

            for i in range(n - 1):
                frac = (i + 1) / n
                alpha = int(20 + frac * 140)
                width = 0.8 + frac * 1.2
                p.setPen(QPen(QColor(cr, cg, cb, alpha), width))
                p.drawLine(QPointF(*points[i]), QPointF(*points[i + 1]))

            for i, (px, py) in enumerate(points[:-1]):
                frac = (i + 1) / n
                alpha = int(30 + frac * 160)
                r = 0.8 + frac * 0.9
                p.setBrush(QBrush(QColor(dr, dg, db, alpha)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(px, py), r, r)

    def _draw_airports(self, p):
        if not _AIRPORT_DB:
            return
        mr = self._max_r()
        for ap in _AIRPORT_DB:
            if haversine_km(self.lat, self.lon, ap["lat"], ap["lon"]) > self.radius_km:
                continue
            px, py = self._to_canvas(ap["lat"], ap["lon"])
            if not (-10 <= px <= SIZE + 10 and -10 <= py <= SIZE + 10):
                continue

            large = ap["large"]
            sz    = 5.0 if large else 3.5
            if large:
                color      = QColor(140, 180, 255, 200)
                label_col  = QColor(160, 200, 255, 210)
                border_col = QColor(100, 140, 220, 140)
            else:
                color      = QColor(100, 140, 210, 130)
                label_col  = QColor(120, 160, 220, 150)
                border_col = QColor(80, 110, 180, 90)

            # Diamond marker
            diamond = QPolygonF([
                QPointF(px,      py - sz),
                QPointF(px + sz, py),
                QPointF(px,      py + sz),
                QPointF(px - sz, py),
            ])
            p.setBrush(QBrush(color))
            p.setPen(QPen(border_col, 1))
            p.drawPolygon(diamond)

            # IATA / ident label
            if ap["label"]:
                p.setFont(QFont("Menlo", 7 if large else 6))
                p.setPen(QPen(label_col, 1))
                p.drawText(QPointF(px + sz + 3, py + 4), ap["label"])

    def _draw_background(self, p):
        p.setBrush(QBrush(QColor(7, 11, 22, 245)))
        p.setPen(QPen(QColor(0, 180, 90, 80), 1.5))
        p.drawRoundedRect(0, 0, SIZE, SIZE + SLIDER_H + STATUS_H, 14, 14)

    def _draw_sweep(self, p):
        cx, cy, mr = self._cx(), self._cy(), self._max_r()

        # QConicalGradient: 0° = 3 o'clock, positive = CCW
        # Our angle: 0° = 12 o'clock (north), positive = CW
        # Conversion: qt_angle = 90 - sweep_angle
        qt_start = 90.0 - self.sweep_angle

        grad = QConicalGradient(cx, cy, qt_start)
        grad.setColorAt(0.000, QColor(0, 180, 90,  120))
        grad.setColorAt(0.055, QColor(0, 150, 70,   65))
        grad.setColorAt(0.120, QColor(0, 110, 50,   22))
        grad.setColorAt(0.155, QColor(0,   0,  0,    0))
        grad.setColorAt(1.000, QColor(0,   0,  0,    0))

        clip = QPainterPath()
        clip.addEllipse(cx - mr, cy - mr, mr * 2, mr * 2)

        p.save()
        p.setClipPath(clip)
        p.setBrush(QBrush(grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(cx - mr, cy - mr, mr * 2, mr * 2)
        p.restore()

        # Leading-edge line
        rad = math.radians(self.sweep_angle)
        ex = cx + mr * math.sin(rad)
        ey = cy - mr * math.cos(rad)
        p.setPen(QPen(QColor(0, 180, 90, 160), 1.5))
        p.drawLine(int(cx), int(cy), int(ex), int(ey))

    def _draw_rings(self, p):
        cx, cy, mr = self._cx(), self._cy(), self._max_r()
        for i in range(1, 5):
            r = mr * i // 4
            alpha = 55 + i * 20
            p.setPen(QPen(QColor(0, 160, 70, alpha), 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(cx - r, cy - r, r * 2, r * 2)
            mi = self.radius_miles * i // 4
            p.setFont(QFont("Menlo", 8))
            p.setPen(QPen(QColor(0, 140, 60, 140), 1))
            p.drawText(cx + r - 34, cy - 5, f"{mi:.0f}mi")

    def _draw_crosshairs(self, p):
        cx, cy = self._cx(), self._cy()
        p.setPen(QPen(QColor(0, 120, 55, 80), 1))
        p.drawLine(cx, 8, cx, SIZE - 8)
        p.drawLine(8, cy, SIZE - 8, cy)

    def _draw_cardinals(self, p):
        cx, cy = self._cx(), self._cy()
        p.setFont(QFont("Menlo", 10, QFont.Weight.Bold))
        p.setPen(QPen(QColor(0, 230, 120), 1))
        for label, x, y in [
            ("N", cx - 5, 17),
            ("S", cx - 5, SIZE - 5),
            ("W", 5,         cy + 5),
            ("E", SIZE - 13, cy + 5),
        ]:
            p.drawText(x, y, label)

    def _draw_center(self, p):
        cx, cy = self._cx(), self._cy()
        p.setBrush(QBrush(QColor(0, 255, 140)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(cx - 4, cy - 4, 8, 8)

    def _draw_flights(self, p):
        hovered_item = None
        for s in self._visible_flights():
            px, py = self._to_canvas(s[6], s[5])
            heading = s[10] or 0
            hovered = (self.hovered_icao == s[0])
            tagged  = s[0] in self._tagged
            self._draw_plane(p, px, py, heading, hovered, tagged)
            if hovered:
                hovered_item = (px, py, s)

        # Second pass: label always drawn after all plane icons
        if hovered_item:
            self._draw_label(p, *hovered_item)

    def _draw_plane(self, p, x, y, heading, hovered, tagged=False):
        rad = math.radians(heading)
        sz = 10 if hovered else 7
        if tagged and hovered:
            color = QColor(255, 120, 80)   # red-orange when tagged + hovered
        elif tagged:
            color = QColor(220, 55, 55)    # red
        elif hovered:
            color = QColor(255, 210, 0)    # yellow
        else:
            color = QColor(0, 255, 160)    # green

        tip   = QPointF(x + sz * math.sin(rad),            y - sz * math.cos(rad))
        left  = QPointF(x + sz * 0.6 * math.sin(rad + 2.4),
                        y - sz * 0.6 * math.cos(rad + 2.4))
        right = QPointF(x + sz * 0.6 * math.sin(rad - 2.4),
                        y - sz * 0.6 * math.cos(rad - 2.4))
        tail  = QPointF(x - sz * 0.35 * math.sin(rad),     y + sz * 0.35 * math.cos(rad))

        p.setBrush(QBrush(color))
        p.setPen(QPen(QColor(0, 60, 30), 1))
        p.drawPolygon(QPolygonF([tip, left, tail, right]))

    def _draw_label(self, p, px, py, state):
        icao24   = state[0]
        callsign = (state[1] or "").strip() or icao24
        alt, spd, vrate = state[7], state[9], state[11]

        # --- build lines ---
        lines = [(callsign, True)]          # (text, bold)

        meta = self._meta_cache.get(icao24)
        if meta is None:
            lines.append(("fetching info…", False))
        else:
            model    = (meta.get("model") or "").strip()
            mfr      = (meta.get("manufacturerName") or "").strip()
            operator = (meta.get("operator") or meta.get("owner") or "").strip()
            reg      = (meta.get("registration") or "").strip()
            cat      = (meta.get("categoryDescription") or "").strip()
            engines  = (meta.get("engines") or "").strip()

            if model:
                label = f"{mfr} {model}".strip() if mfr and mfr.lower() not in model.lower() else model
                lines.append((label, False))
            if operator:
                lines.append((operator, False))
            if reg:
                lines.append((reg, False))
            if cat and "no adsb" not in cat.lower() and "no ads-b" not in cat.lower():
                lines.append((cat, False))
            if engines and not model:
                lines.append((engines, False))

        # route
        route_data = self._route_cache.get(callsign, {}) or {}
        airports = route_data.get("route", [])
        if len(airports) >= 2:
            def ap_name(code):
                n = self._airport_cache.get(code)
                if n is None:
                    return code            # still fetching
                # Shorten long names: "San Francisco International Airport" → "San Francisco Intl"
                n = n.replace(" International Airport", " Intl").replace(" Airport", "")
                return n
            lines.append((f"{ap_name(airports[0])}  →  {ap_name(airports[-1])}", False))

        # flight dynamics
        alt_s   = f"{alt * 3.281:,.0f} ft" if alt else "—"
        spd_s   = f"{spd * 1.944:.0f} kts" if spd else "—"
        if vrate and abs(vrate) > 10:
            arrow = "↑" if vrate > 0 else "↓"
            vr_s  = f"  {arrow} {abs(vrate * 196.85):.0f} fpm"
        else:
            vr_s = ""
        lines.append((f"{alt_s}   {spd_s}{vr_s}", False))

        # --- measure & draw card ---
        font_bold   = QFont("Menlo", 9, QFont.Weight.Bold)
        font_normal = QFont("Menlo", 9)
        fm = QFontMetrics(font_normal)
        line_h  = fm.height() + 3
        card_w  = max(QFontMetrics(font_bold if b else font_normal).horizontalAdvance(t)
                      for t, b in lines) + 20
        card_h  = len(lines) * line_h + 12

        # position: prefer right of plane, flip left if near edge, avoid top/bottom clip
        lx = int(px) + 16
        ly = int(py) - card_h // 2
        if lx + card_w > SIZE - 8:
            lx = int(px) - card_w - 10
        lx = max(4, min(lx, SIZE - card_w - 4))   # clamp within radar width
        ly = max(8, min(ly, SIZE - card_h - 8))

        # background card
        p.setBrush(QBrush(QColor(4, 16, 9, 235)))
        p.setPen(QPen(QColor(0, 200, 90, 160), 1))
        p.drawRoundedRect(lx, ly, card_w, card_h, 7, 7)

        # connector dot
        p.setBrush(QBrush(QColor(0, 255, 140)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(int(px) - 3, int(py) - 3, 6, 6)

        # text lines
        for i, (text, bold) in enumerate(lines):
            p.setFont(font_bold if bold else font_normal)
            color = QColor(0, 255, 150) if bold else QColor(0, 210, 110)
            p.setPen(QPen(color, 1))
            p.drawText(lx + 8, ly + 10 + i * line_h, text)

    def _draw_slider(self, p):
        tx0, tx1, tw, ty = self._slider_geo()
        thumb_x = self._miles_to_x(self.radius_miles)

        # Track
        p.setBrush(QBrush(QColor(0, 22, 11)))
        p.setPen(QPen(QColor(0, 70, 35), 1))
        p.drawRoundedRect(tx0, ty - 3, tw, 6, 3, 3)

        # Fill
        fill_w = thumb_x - tx0
        if fill_w > 0:
            p.setBrush(QBrush(QColor(0, 150, 70)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(tx0, ty - 3, fill_w, 6, 3, 3)

        # Thumb
        p.setBrush(QBrush(QColor(0, 255, 140)))
        p.setPen(QPen(QColor(0, 80, 40), 1))
        p.drawEllipse(thumb_x - 7, ty - 7, 14, 14)

        # End labels
        p.setFont(QFont("Menlo", 8))
        p.setPen(QPen(QColor(0, 150, 70), 1))
        p.drawText(tx0, ty + 18, "5 mi")
        p.drawText(tx1 - 28, ty + 18, "75 mi")

        # Current value above thumb
        val = f"{self.radius_miles:.0f} mi"
        p.setFont(QFont("Menlo", 9, QFont.Weight.Bold))
        p.setPen(QPen(QColor(0, 255, 140), 1))
        fm = QFontMetrics(p.font())
        p.drawText(thumb_x - fm.horizontalAdvance(val) // 2, ty - 11, val)

    def _draw_status(self, p):
        count = len(self._visible_flights())
        ts = self.last_updated.strftime("%H:%M:%S") if self.last_updated else "fetching…"
        text = f"{self.city}  ·  {count} aircraft  ·  {ts}"

        p.setFont(QFont("Menlo", 10))
        p.setPen(QPen(QColor(0, 200, 100), 1))
        fm = QFontMetrics(p.font())
        x = (SIZE - fm.horizontalAdvance(text)) // 2
        p.drawText(x, SIZE + SLIDER_H + 28, text)

    # ------------------------------------------------------------------
    # Interaction
    # ------------------------------------------------------------------

    def mousePressEvent(self, event):
        canvas_y = event.position().y() - ARROW_H
        x = int(event.position().x())
        tx0, tx1, _, ty = self._slider_geo()

        if SIZE <= canvas_y <= SIZE + SLIDER_H and tx0 - 10 <= x <= tx1 + 10:
            self._dragging_slider = True
            self._update_slider_x(x)
            return

        # Toggle tag on clicked plane
        if canvas_y < SIZE:
            for s in self._visible_flights():
                px, py = self._to_canvas(s[6], s[5])
                if (x - px) ** 2 + (canvas_y - py) ** 2 < 144:
                    self._tagged.symmetric_difference_update({s[0]})
                    self.update()
                    break

    def mouseMoveEvent(self, event):
        x = event.position().x()
        canvas_y = event.position().y() - ARROW_H

        if self._dragging_slider:
            self._update_slider_x(int(x))
            return

        hit = None
        hit_state = None
        for s in self._visible_flights():
            px, py = self._to_canvas(s[6], s[5])
            dx = x - px
            dy = canvas_y - py
            if dx * dx + dy * dy < 144:
                hit = s[0]
                hit_state = s
                break
        if hit != self.hovered_icao:
            self.hovered_icao = hit
            if hit_state is not None:
                self._fetch_hover_info(hit_state)
            self.update()

    def mouseReleaseEvent(self, _event):
        self._dragging_slider = False

    def wheelEvent(self, event):
        step = 5.0 if event.angleDelta().y() > 0 else -5.0
        self.radius_miles = max(float(MILES_MIN), min(float(MILES_MAX),
                                                       self.radius_miles + step))
        self.radius_km = self.radius_miles * KM_PER_MILE
        self.radius_changed.emit(self.radius_km)
        self.update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.hide()

    def _update_slider_x(self, x):
        self.radius_miles = self._x_to_miles(x)
        self.radius_km = self.radius_miles * KM_PER_MILE
        self.hovered_icao = None
        self.radius_changed.emit(self.radius_km)
        self.update()

    # ------------------------------------------------------------------
    # Async info fetching
    # ------------------------------------------------------------------

    def _fetch_hover_info(self, state):
        icao24   = state[0]
        callsign = (state[1] or "").strip()

        if icao24 not in self._meta_cache:
            self._meta_cache[icao24] = None          # None = pending
            threading.Thread(
                target=self._bg_fetch_meta, args=(icao24,), daemon=True
            ).start()

        if callsign and callsign not in self._route_cache:
            self._route_cache[callsign] = None
            threading.Thread(
                target=self._bg_fetch_route, args=(callsign,), daemon=True
            ).start()

    def _bg_fetch_meta(self, icao24):
        self._meta_cache[icao24] = fetch_aircraft_metadata(icao24)
        self._info_ready.emit()

    def _bg_fetch_route(self, callsign):
        route = fetch_route(callsign)
        self._route_cache[callsign] = route
        airports = (route or {}).get("route", [])
        for ap in airports:
            if ap and ap not in self._airport_cache:
                self._airport_cache[ap] = None
                threading.Thread(
                    target=self._bg_fetch_airport, args=(ap,), daemon=True
                ).start()
        self._info_ready.emit()

    def _bg_fetch_airport(self, icao):
        self._airport_cache[icao] = fetch_airport_name(icao)
        self._info_ready.emit()


# ---------------------------------------------------------------------------
# Tray / app shell
# ---------------------------------------------------------------------------

class FlightRadarApp:
    def __init__(self):
        self.qt = QApplication(sys.argv)
        self.qt.setQuitOnLastWindowClosed(False)

        self.lat = float(os.environ.get("RADAR_LAT", 37.7749))
        self.lon = float(os.environ.get("RADAR_LON", -122.4194))
        self.city = os.environ.get("RADAR_CITY", "San Francisco")

        self.radar = RadarWidget(self.lat, self.lon, self.city)

        self.fetcher = FlightFetcher(self.lat, self.lon)
        self.fetcher.updated.connect(self.radar.update_flights)
        self.fetcher.start()

        self.tray = QSystemTrayIcon(self._make_icon(), self.qt)
        self.tray.setToolTip("Flight Radar")
        # No context menu — left-click opens popup directly.
        # Right-click (Context reason) is handled manually in _on_activate.
        self.tray.activated.connect(self._on_activate)
        self.tray.show()

    # ------------------------------------------------------------------

    def _make_icon(self):
        pm = QPixmap(22, 22)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setFont(QFont("Apple Color Emoji", 14))
        p.drawText(1, 18, "✈")
        p.end()
        return QIcon(pm)

    def _on_activate(self, reason):
        AR = QSystemTrayIcon.ActivationReason
        if reason in (AR.Trigger, AR.DoubleClick):
            self._toggle_radar()
        elif reason == AR.Context:
            m = QMenu()
            m.addAction("Quit", self.qt.quit)
            m.exec(QCursor.pos())

    def _toggle_radar(self):
        if self.radar.isVisible():
            self.radar.hide()
            return

        # Use the cursor position to find which screen the icon is on.
        cursor = QCursor.pos()
        screen = self.qt.screenAt(cursor) or self.qt.primaryScreen()
        sg = screen.geometry()   # global coords of this screen

        # Try tray geometry for precise icon center; fall back to cursor x.
        geo = self.tray.geometry()
        geo_bottom = geo.y() + geo.height()
        in_menu_bar = sg.y() < geo_bottom < sg.y() + sg.height() // 2
        if geo.isValid() and geo.width() > 0 and in_menu_bar:
            icon_cx = geo.x() + geo.width() // 2
            ry = geo_bottom
        else:
            icon_cx = cursor.x()
            ry = sg.y() + 36          # just below this screen's menu bar

        rx = max(sg.x() + 8,
                 min(icon_cx - SIZE // 2, sg.x() + sg.width() - SIZE - 8))
        self.radar.arrow_x = icon_cx - rx
        self.radar.move(rx, ry)
        self.radar.show()
        self.radar.raise_()

    def run(self):
        sys.exit(self.qt.exec())


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    FlightRadarApp().run()
