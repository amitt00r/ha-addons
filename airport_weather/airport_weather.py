"""Airport Weather add-on.

Polls aviationweather.gov for one station's METAR (observed weather, issued every 30 min plus SPECIs) and
publishes it as MQTT-discovered sensors: an HA weather condition, cloud coverage, temperature, dew point,
humidity, pressure, wind, visibility, observation time and the raw report.
"""
import json
import math
import os
import time
import urllib.request

import paho.mqtt.client as mqtt

OPTS = json.load(open("/data/options.json"))
STATION = OPTS["station"].upper()
PREFIX = OPTS["entity_prefix"]
POLL = OPTS["poll_minutes"] * 60
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")

BASE = f"airport_weather/{STATION.lower()}"
AVAIL = f"{BASE}/availability"
STATE = f"{BASE}/state"
UID = f"airport_weather_{STATION.lower()}"
OKTA_PCT = {"SKC": 0, "CLR": 0, "NSC": 0, "NCD": 0, "CAVOK": 0, "FEW": 19, "SCT": 44, "BKN": 75, "OVC": 100,
            "OVX": 100, "VV": 100}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_json(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "ha-airport-weather/1.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def supervisor(path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    return http_json("http://supervisor" + path, body,
                     {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})


# ---------------------------------------------------------------- METAR -> HA
# Google Weather is the master vocabulary (user, 2026-11-30): Hybrid Weather falls back to Google, so an observed
# condition must mean what Google's would. A METAR is mapped to the Google WeatherCondition type a forecaster would
# give it, then through HA's own google_weather table (copied verbatim below, HA 2026.8). Consequences, by design:
# Google has no fog/mist/haze/dust type (sky decides; the visibility sensor still shows it), no dry thunder (any TS =
# lightning-rainy), and FEW clouds = MOSTLY_CLEAR = partlycloudy, exactly as Google shows it.
GOOGLE_TO_HA = {
    "CLEAR": "sunny", "MOSTLY_CLEAR": "partlycloudy", "PARTLY_CLOUDY": "partlycloudy",
    "MOSTLY_CLOUDY": "cloudy", "CLOUDY": "cloudy", "WINDY": "windy", "WIND_AND_RAIN": "rainy",
    "LIGHT_RAIN_SHOWERS": "rainy", "CHANCE_OF_SHOWERS": "rainy", "SCATTERED_SHOWERS": "rainy", "RAIN_SHOWERS": "rainy",
    "HEAVY_RAIN_SHOWERS": "pouring", "LIGHT_TO_MODERATE_RAIN": "rainy", "MODERATE_TO_HEAVY_RAIN": "pouring",
    "RAIN": "rainy", "LIGHT_RAIN": "rainy", "HEAVY_RAIN": "pouring", "RAIN_PERIODICALLY_HEAVY": "pouring",
    "LIGHT_SNOW_SHOWERS": "snowy", "CHANCE_OF_SNOW_SHOWERS": "snowy", "SCATTERED_SNOW_SHOWERS": "snowy",
    "SNOW_SHOWERS": "snowy", "HEAVY_SNOW_SHOWERS": "snowy", "LIGHT_TO_MODERATE_SNOW": "snowy",
    "MODERATE_TO_HEAVY_SNOW": "snowy", "SNOW": "snowy", "LIGHT_SNOW": "snowy", "HEAVY_SNOW": "snowy",
    "SNOWSTORM": "snowy", "SNOW_PERIODICALLY_HEAVY": "snowy", "HEAVY_SNOW_STORM": "snowy", "BLOWING_SNOW": "snowy",
    "RAIN_AND_SNOW": "snowy-rainy", "HAIL": "hail", "HAIL_SHOWERS": "hail",
    "THUNDERSTORM": "lightning-rainy", "THUNDERSHOWER": "lightning-rainy", "LIGHT_THUNDERSTORM_RAIN": "lightning-rainy",
    "SCATTERED_THUNDERSTORMS": "lightning-rainy", "HEAVY_THUNDERSTORM": "lightning-rainy",
}
CONDITIONS = sorted(set(GOOGLE_TO_HA.values()))
RAIN = {"RA", "DZ", "UP"}            # liquid (UP = unknown precipitation, automated stations)
FROZEN = {"SN", "SG", "IC"}           # snow, snow grains, ice crystals
WINDY_KT = 17      # NWS "windy": sustained 20 mph (32 km/h) or more, or
GUST_KT = 26       # gusts of 30 mph (48 km/h) or more


def wx_groups(s):
    """METAR present-weather groups -> [(intensity, vicinity, {2-letter codes})]: '-RA BR VCSH' -> 3 groups."""
    out = []
    for tok in (s or "").upper().split():
        inten = tok[0] if tok[:1] in "+-" else ""
        tok = tok.lstrip("+-")
        vc = tok.startswith("VC")
        tok = tok[2:] if vc else tok
        out.append((inten, vc, {tok[i:i + 2] for i in range(0, len(tok), 2)}))
    return out


def google_type(m):
    """METAR -> Google WeatherCondition type. Order: hail, thunder, snow, rain, wind, then the sky."""
    g = wx_groups(m.get("wxString"))
    here = [(i, c) for i, vc, c in g if not vc]
    codes = set().union(*(c for _, c in here)) if here else set()
    near = set().union(*(c for _, vc, c in g if vc)) if g else set()
    wet = [i for i, c in here if c & (RAIN | FROZEN | {"SH", "TS", "GR", "GS", "PL"})]   # intensity = falling groups only
    heavy = "+" in wet                                    # ("-RA BR" is light rain: BR carries no sign)
    light = bool(wet) and all(i == "-" for i in wet)
    windy = (m.get("wspd") or 0) >= WINDY_KT or (m.get("wgst") or 0) >= GUST_KT
    if codes & {"GR", "GS", "PL"}:                       # hail, small hail, ice pellets (Google has no pellets)
        return "HAIL_SHOWERS" if "SH" in codes else "HAIL"
    if "TS" in codes or "FC" in codes:                   # FC (funnel cloud) only comes with storms
        if heavy or "FC" in codes:
            return "HEAVY_THUNDERSTORM"
        if light:
            return "LIGHT_THUNDERSTORM_RAIN"
        return "THUNDERSHOWER" if "SH" in codes else "THUNDERSTORM"
    if "TS" in near:                                     # thunder in the vicinity (8-16 km; home is 9 km from HAL)
        return "SCATTERED_THUNDERSTORMS"
    if codes & FROZEN:
        if codes & RAIN or "FZ" in codes:
            return "RAIN_AND_SNOW"
        if "BL" in codes or "DR" in codes:
            return "BLOWING_SNOW"
        if "SH" in codes:
            return "HEAVY_SNOW_SHOWERS" if heavy else "LIGHT_SNOW_SHOWERS" if light else "SNOW_SHOWERS"
        return "HEAVY_SNOW" if heavy else "LIGHT_SNOW" if light else "SNOW"
    if codes & RAIN or "SH" in codes:
        if "FZ" in codes:                                # freezing rain/drizzle: Google's nearest is rain-and-snow
            return "RAIN_AND_SNOW"
        if windy:
            return "WIND_AND_RAIN"
        if "SH" in codes:
            return "HEAVY_RAIN_SHOWERS" if heavy else "LIGHT_RAIN_SHOWERS" if light else "RAIN_SHOWERS"
        if codes & RAIN == {"DZ"}:                       # drizzle is light rain, whatever its intensity sign
            return "LIGHT_RAIN"
        return "HEAVY_RAIN" if heavy else "LIGHT_RAIN" if light else "RAIN"
    if "SH" in near:
        return "SCATTERED_SHOWERS"
    # squall, dust/sand storm, dust whirls, blowing dust/sand/spray, or a strong wind with nothing falling
    if windy or codes & {"SQ", "SS", "DS", "PO", "BL"}:
        return "WINDY"
    # sky: Google's own five steps; fog (FG) or an obscured sky (VV) hides it = CLOUDY. Mist/haze don't change it.
    pct = cloud_pct(m)
    if "FG" in codes and not codes & {"MI", "BC", "PR"} or pct >= 100:
        return "CLOUDY"            # OVC / VV / fog
    if pct >= 75:
        return "MOSTLY_CLOUDY"     # BKN
    if pct >= 44:
        return "PARTLY_CLOUDY"     # SCT
    if pct > 0:
        return "MOSTLY_CLEAR"      # FEW
    return "CLEAR"


def condition(m):
    """HA condition, day form (sunny at night means clear; Hybrid Weather flips it after sunset, as google_weather does)."""
    return GOOGLE_TO_HA[google_type(m)]


def cloud_pct(m):
    covers = [c.get("cover") for c in (m.get("clouds") or [])] or [m.get("cover") or "CLR"]
    return max(OKTA_PCT.get(c, 0) for c in covers)


def humidity(t, td):
    if t is None or td is None:
        return None
    f = lambda x: math.exp(17.625 * x / (243.04 + x))
    return round(100 * f(td) / f(t))


def visibility_km(v):
    if v is None:
        return None
    if isinstance(v, str):   # "10+" statute miles
        v = float(v.rstrip("+"))
    return round(v * 1.609344, 1)


def kmh(kt):
    return None if kt is None else round(kt * 1.852, 1)


def payload(m):
    clouds = ", ".join(f"{c['cover']} {c['base']} ft" if c.get("base") else c["cover"] for c in (m.get("clouds") or []))
    wdir = m.get("wdir")
    return {
        "condition": condition(m),
        "google_type": google_type(m),
        "cloud_coverage": cloud_pct(m),
        "temperature": m.get("temp"),
        "dew_point": m.get("dewp"),
        "humidity": humidity(m.get("temp"), m.get("dewp")),
        "pressure": m.get("altim"),
        "wind_speed": kmh(m.get("wspd")),
        "wind_gust": kmh(m.get("wgst")) or kmh(m.get("wspd")),
        "wind_bearing": wdir if isinstance(wdir, (int, float)) else None,   # "VRB" = variable
        "visibility": visibility_km(m.get("visib")),
        "observed": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(m["obsTime"])),
        "raw": m.get("rawOb", ""),
        "weather": m.get("wxString") or "",
        "clouds": clouds or "clear",
        "station": m.get("name", STATION),
    }


# ---------------------------------------------------------------- discovery
SENSORS = [
    # key, name, unit, device_class, state_class, icon, extra
    ("condition", "Condition", None, "enum", None, "mdi:weather-partly-cloudy",
     {"options": CONDITIONS, "json_attributes_topic": STATE,
      "json_attributes_template": "{{ {'raw': value_json.raw, 'weather': value_json.weather, 'google_type': value_json.google_type, "
                                  "'clouds': value_json.clouds, 'station': value_json.station} | tojson }}"}),
    ("cloud_coverage", "Cloud coverage", "%", None, "measurement", "mdi:cloud-percent", {}),
    ("temperature", "Temperature", "°C", "temperature", "measurement", None, {}),
    ("dew_point", "Dew point", "°C", "temperature", "measurement", None, {}),
    ("humidity", "Humidity", "%", "humidity", "measurement", None, {}),
    ("pressure", "Pressure", "hPa", "atmospheric_pressure", "measurement", None, {}),
    ("wind_speed", "Wind speed", "km/h", "wind_speed", "measurement", None, {}),
    ("wind_gust", "Wind gust", "km/h", "wind_speed", "measurement", None, {}),
    ("wind_bearing", "Wind bearing", "°", "wind_direction", "measurement_angle", None, {}),
    ("visibility", "Visibility", "km", "distance", "measurement", "mdi:eye", {}),
    ("observed", "Observed", None, "timestamp", None, None, {}),
    ("raw", "METAR", None, None, None, "mdi:airplane", {}),
]


def device():
    return {"identifiers": [UID], "name": f"Airport Weather {STATION}", "manufacturer": "aviationweather.gov",
            "model": "METAR", "suggested_area": "Outside"}


def publish_discovery(c):
    for key, name, unit, dc, sc, icon, extra in SENSORS:
        cfg = {"name": name, "unique_id": f"{UID}_{key}", "default_entity_id": f"sensor.{PREFIX}_{key}",
               "state_topic": STATE, "value_template": f"{{{{ value_json.{key} }}}}",
               "availability_topic": AVAIL, "device": device(), **extra}
        if unit:
            cfg["unit_of_measurement"] = unit
        if dc:
            cfg["device_class"] = dc
        if sc:
            cfg["state_class"] = sc
        if icon:
            cfg["icon"] = icon
        c.publish(f"homeassistant/sensor/{UID}/{key}/config", json.dumps(cfg), qos=1, retain=True)
    c.publish(AVAIL, "online", qos=1, retain=True)


# ---------------------------------------------------------------- loops
def metar_loop(c):
    last = None
    while True:
        try:
            data = http_json(f"https://aviationweather.gov/api/data/metar?format=json&ids={STATION}")
            if data:
                p = payload(data[0])
                c.publish(STATE, json.dumps(p), qos=1, retain=True)
                if p["raw"] != last:
                    log("METAR", p["raw"], "->", p["google_type"], "->", p["condition"])
                    last = p["raw"]
            else:
                log("no METAR returned for", STATION)
        except Exception as e:
            log("METAR fetch failed:", e)
        time.sleep(POLL)


def main():
    m = supervisor("/services/mqtt")["data"]
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"airport_weather_{STATION.lower()}")
    if m.get("username"):
        c.username_pw_set(m["username"], m.get("password"))
    c.will_set(AVAIL, "offline", qos=1, retain=True)

    def on_connect(cl, _u, _f, rc, _p=None):
        log("MQTT connected", rc)
        cl.subscribe("homeassistant/status")
        publish_discovery(cl)

    def on_message(cl, _u, msg):
        if msg.topic == "homeassistant/status" and msg.payload == b"online":
            publish_discovery(cl)

    c.on_connect = on_connect
    c.on_message = on_message
    c.connect(m["host"], int(m["port"]))
    c.loop_start()
    log(f"station {STATION}, poll {POLL}s")
    metar_loop(c)


if __name__ == "__main__":
    main()
