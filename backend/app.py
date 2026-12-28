"""
IVEMPS-Lite Backend — Week 1/2 skeleton
Flask + SQLAlchemy (SQLite for now, easy to swap to PostgreSQL later
by just changing the DATABASE_URL — same code, no rewrite needed)

Endpoints:
  POST /readings         -> ESP32 sends a new sensor reading here
  GET  /readings/latest   -> dashboard asks: "what's the most recent reading?"
  GET  /readings          -> dashboard asks: "give me history" (for the graph)
  GET  /forecast           -> stub for now, Week 3 will fill this in with the ML model
"""

from flask import Flask, request, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_cors import CORS
from datetime import datetime, timedelta
import os
import requests as http_requests

app = Flask(__name__)
CORS(app)  # allows requests from ANY frontend domain — fine for a student project/demo

# ---------- TELEGRAM ALERTS ----------
# Chosen over WhatsApp sandbox: no 24-hour session window, no 3-day re-join
# expiry, no template approval needed - just works indefinitely once set up.
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')

if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
    print("Telegram alert config loaded.")
else:
    print("WARNING: Telegram credentials not set — alerts disabled.")

# Cooldown so we don't spam with a message every single reading
# while emissions stay in Danger for an extended period.
last_alert_time = None
ALERT_COOLDOWN_MINUTES = 2

def send_danger_alert(reading):
    global last_alert_time
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return  # Telegram not configured, silently skip

    now = datetime.utcnow()
    if last_alert_time and (now - last_alert_time) < timedelta(minutes=ALERT_COOLDOWN_MINUTES):
        return  # still in cooldown, skip to avoid spamming

    # Convert stored UTC timestamp to IST (UTC+5:30) for display
    ist_time = reading.timestamp + timedelta(hours=5, minutes=30)

    message_text = (
        f"🚨 <b>IVEMPS-Lite ALERT</b> 🚨\n"
        f"<b>DANGER</b> emission levels detected!\n\n"
        f"🫧 <b>CO2:</b> {reading.co2_ppm} ppm\n"
        f"🔥 <b>CO:</b> {reading.co_ppm} ppm\n"
        f"💨 <b>Smoke/HC:</b> {reading.smoke_ppm} ppm\n\n"
        f"🕒 {ist_time.strftime('%d %b %Y, %I:%M:%S %p')} IST"
    )

    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        response = http_requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message_text,
            "parse_mode": "HTML"
        })
        if response.status_code == 200:
            last_alert_time = now
            print("Telegram alert sent successfully.")
        else:
            print(f"Telegram alert failed: {response.status_code} {response.text}")
    except Exception as e:
        print(f"Failed to send Telegram alert: {e}")

# ---------- FORECASTING: TREND EXTRAPOLATION + THE SAME FUZZY RULES AS THE DEVICE ----------
# Method (mirrors the "gas concentration approach" of the base paper, with a linear
# predictor in place of N-HiTS): fit a straight line through the last TREND_POINTS readings
# of each gas, project it HORIZON_STEPS readings ahead (~3 s each), then classify the
# projected values with the device's own fuzzy rules.
# Evaluated on 1 hour of real device data (902 windows): 93.9% accuracy, Danger F1 0.75.
TREND_POINTS = 4
HORIZON_STEPS = 5
HORIZON_SECONDS = 15
MAX_SPAN_SECONDS = 30      # if the last readings span a long pause, don't trust the slope
SAT_PPM = 10000            # MQ ppm formulas saturate/explode outside the datasheet range

# Trapezoid corners (a, b, c, d). KEEP IN SYNC with the firmware's classifyCO2/CO/Smoke.
ZONES = {
    "co2":   {"low": (0, 0, 15, 20),     "medium": (15, 20, 45, 55),   "high": (45, 55, 1e9, 1e9)},
    "co":    {"low": (0, 0, 1.3, 1.7),  "medium": (1.3, 1.7, 2.6, 3.0), "high": (2.6, 3.0, 1e9, 1e9)},
    "smoke": {"low": (0, 0, 30, 40),     "medium": (30, 40, 80, 100),   "high": (80, 100, 1e9, 1e9)},
}

def trapezoid(x, a, b, c, d):
    if x <= a or x >= d:
        return 0.0
    if b <= x <= c:
        return 1.0
    if x < b:
        return (x - a) / (b - a)
    return (d - x) / (d - c)

def dominant_class(gas, x):
    z = ZONES[gas]
    low, med, high = (trapezoid(x, *z["low"]), trapezoid(x, *z["medium"]), trapezoid(x, *z["high"]))
    if high >= med and high >= low:
        return 2
    return 1 if med >= low else 0

def fuzzy_rating(co2, co, smoke):
    classes = [dominant_class("co2", co2), dominant_class("co", co), dominant_class("smoke", smoke)]
    if 2 in classes:
        return "Danger"
    if classes == [0, 0, 0]:
        return "Safe"
    return "Warning"

def slope(values):
    """Least-squares slope of values against 0,1,2,... (per reading)."""
    n = len(values)
    xm = (n - 1) / 2.0
    ym = sum(values) / n
    num = sum((i - xm) * (v - ym) for i, v in enumerate(values))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den if den else 0.0

# ---------- DATABASE CONFIG ----------
# SQLite for local development: creates a single file "ivemps.db" in this folder.
# Later, to move to PostgreSQL (cloud), we ONLY change this one line —
# nothing else in the code changes. That's the benefit of using an ORM (SQLAlchemy).
import os

app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///ivemps.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

# ---------- DATABASE MODEL ----------
# This class defines the "shape" of one row in our readings table.
# Think of it as designing the columns of a spreadsheet.
class Reading(db.Model):
    id = db.Column(db.Integer, primary_key=True)          # auto-incrementing row ID
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)  # when it was recorded
    co2_ppm = db.Column(db.Float, nullable=False)
    co_ppm = db.Column(db.Float, nullable=False)
    smoke_ppm = db.Column(db.Float, nullable=False)
    safety_rating = db.Column(db.String(20), default="Unknown")  # Safe / Warning / Danger

    def to_dict(self):
        # Converts a database row into a plain Python dictionary,
        # which Flask can then easily turn into JSON to send to the dashboard.
        return {
            "id": self.id,
            "timestamp": self.timestamp.isoformat(),
            "co2_ppm": self.co2_ppm,
            "co_ppm": self.co_ppm,
            "smoke_ppm": self.smoke_ppm,
            "safety_rating": self.safety_rating,
        }

# Create the database file + table the first time the app runs
with app.app_context():
    db.create_all()

# ---------- ROUTES (ENDPOINTS) ----------

@app.route('/readings', methods=['POST'])
def add_reading():
    """
    ESP32 (or our test script) sends a JSON body like:
    {
        "co2_ppm": 420.5,
        "co_ppm": 3.2,
        "smoke_ppm": 15.0,
        "safety_rating": "Safe"
    }
    """
    data = request.get_json()

    if not data or "co2_ppm" not in data:
        return jsonify({"error": "Missing required fields"}), 400

    new_reading = Reading(
        co2_ppm=data.get("co2_ppm"),
        co_ppm=data.get("co_ppm"),
        smoke_ppm=data.get("smoke_ppm"),
        safety_rating=data.get("safety_rating", "Unknown"),
    )
    db.session.add(new_reading)
    db.session.commit()

    if new_reading.safety_rating == "Danger":
        send_danger_alert(new_reading)

    return jsonify({"message": "Reading saved", "data": new_reading.to_dict()}), 201


@app.route('/readings/latest', methods=['GET'])
def get_latest_reading():
    """Dashboard calls this to show the current live values."""
    latest = Reading.query.order_by(Reading.id.desc()).first()
    if not latest:
        return jsonify({"message": "No readings yet"}), 404
    return jsonify(latest.to_dict())


@app.route('/readings', methods=['GET'])
def get_all_readings():
    """Dashboard calls this to draw the historical graph. Returns last 200 readings."""
    readings = Reading.query.order_by(Reading.id.desc()).limit(200).all()
    return jsonify([r.to_dict() for r in reversed(readings)])


@app.route('/forecast', methods=['GET'])
def get_forecast():
    """Projects the latest readings ~15 s ahead and rates the projected values with the fuzzy rules."""
    recent = Reading.query.order_by(Reading.id.desc()).limit(TREND_POINTS).all()
    recent = list(reversed(recent))  # oldest first

    if len(recent) < TREND_POINTS:
        return jsonify({
            "message": f"Not enough data yet - need {TREND_POINTS} readings, have {len(recent)}",
            "predicted_safety_rating": "Unknown"
        }), 200

    span = (recent[-1].timestamp - recent[0].timestamp).total_seconds()
    use_trend = span <= MAX_SPAN_SECONDS

    projected = {}
    for key, attr in (("co2", "co2_ppm"), ("co", "co_ppm"), ("smoke", "smoke_ppm")):
        values = [min(getattr(r, attr), SAT_PPM) for r in recent]
        s_ = slope(values) if use_trend else 0.0
        projected[key] = round(min(max(values[-1] + s_ * HORIZON_STEPS, 0.0), SAT_PPM), 1)

    return jsonify({
        "predicted_safety_rating": fuzzy_rating(projected["co2"], projected["co"], projected["smoke"]),
        "method": "trend extrapolation + fuzzy rules" if use_trend else "latest values (readings too far apart for a trend)",
        "horizon_seconds": HORIZON_SECONDS,
        "projected": {"co2_ppm": projected["co2"], "co_ppm": projected["co"], "smoke_ppm": projected["smoke"]},
        "based_on_readings": len(recent)
    })


@app.route('/', methods=['GET'])
def health_check():
    """Simple route to confirm the server is alive — visit this in a browser to test."""
    return jsonify({"status": "IVEMPS-Lite backend is running"})


if __name__ == '__main__':
    # host='0.0.0.0' makes it reachable from other devices on the same WiFi
    # (important later — your ESP32 needs to reach this server over WiFi)
    app.run(host='0.0.0.0', port=5000, debug=True)
