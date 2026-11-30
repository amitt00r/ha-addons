## 1.1.0

- Condition now follows Google Weather's vocabulary (METAR → Google condition type → HA, using HA's google_weather table),
  so it matches the Google fallback: every METAR weather code is mapped (intensity, vicinity thunder/showers, freezing
  rain, squalls, dust storms, wind). FEW clouds now read `partlycloudy` (Google's "mostly clear"); thunder is always
  `lightning-rainy`; fog/mist/haze no longer change the condition. New attribute `google_type`.

## 1.0.0

- First version: METAR → MQTT sensors (condition, clouds, temperature, humidity, wind, pressure, visibility, raw report).
