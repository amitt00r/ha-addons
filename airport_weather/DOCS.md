# Airport Weather

Observed current weather from an airport's METAR reports (aviationweather.gov, no API key), published to Home
Assistant over MQTT discovery. Forecast providers present their model forecast as "current" conditions; a METAR is
what was actually observed.

Needs the Mosquitto broker add-on and the MQTT integration.

## Sensors

`sensor.<prefix>_condition` (an HA weather condition, day form: `sunny` at night means clear), `_cloud_coverage`,
`_temperature`, `_dew_point`, `_humidity` (from temperature and dew point), `_pressure`, `_wind_speed`, `_wind_gust`,
`_wind_bearing`, `_visibility`, `_observed`, `_raw`.

Condition uses **Google Weather's vocabulary**, so it agrees with a Google Weather entity used as a fallback: each
report is mapped to the Google `WeatherCondition` type a forecaster would give it (attribute `google_type`), then through
Home Assistant's own `google_weather` table to an HA condition. Weather codes decide first (hail, thunderstorm incl. in the
vicinity, snow, rain/drizzle/showers with their intensity, showers in the vicinity, then wind: sustained 17 kt / gusts
26 kt, squalls, dust or sand storms), else the sky: clear = sunny, FEW = mostly clear and SCT = partly cloudy (both
`partlycloudy`), BKN/OVC/fog/obscured = cloudy. Google has no fog, mist, haze or dust condition, so those leave the
condition to the sky; `_visibility` still shows them. Possible states: sunny, partlycloudy, cloudy, windy, rainy,
pouring, snowy, snowy-rainy, hail, lightning-rainy.
