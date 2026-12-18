"""Where the sun is, so the pages can turn dark at sunset. Worked out here, to within a minute or so."""
import math
import time
from typing import Optional, Tuple

SUNSET = -0.833  # degrees: the sun's top edge on the horizon, allowing for the air bending its light


def elevation(latitude: float, longitude: float, when: float) -> float:
    """The sun's height above the horizon in degrees, at a Unix time (the US Naval Observatory's short method)."""
    d = when / 86400.0 - 10957.5  # days since noon UTC on 1 January 2000
    anomaly = math.radians((357.529 + 0.98560028 * d) % 360)
    mean = (280.459 + 0.98564736 * d) % 360
    ecliptic = math.radians(mean + 1.915 * math.sin(anomaly) + 0.020 * math.sin(2 * anomaly))
    tilt = math.radians(23.439 - 0.00000036 * d)
    right_ascension = math.atan2(math.cos(tilt) * math.sin(ecliptic), math.cos(ecliptic))
    declination = math.asin(math.sin(tilt) * math.sin(ecliptic))
    sidereal = (18.697374558 + 24.06570982441908 * d) % 24  # hours, at Greenwich
    hour_angle = math.radians(sidereal * 15 + longitude) - right_ascension
    lat = math.radians(latitude)
    return math.degrees(math.asin(math.sin(lat) * math.sin(declination)
                                  + math.cos(lat) * math.cos(declination) * math.cos(hour_angle)))


def daylight(latitude: float, longitude: float, now: Optional[float] = None) -> Tuple[bool, Optional[int]]:
    """Whether the sun is up, and when that next changes: within two days, or None (a polar summer or winter)."""
    now = time.time() if now is None else now
    up = elevation(latitude, longitude, now) > SUNSET
    step, start = 600, now
    while start < now + 2 * 86400:
        end = start + step
        if (elevation(latitude, longitude, end) > SUNSET) != up:
            while end - start > 1:
                middle = (start + end) / 2
                if (elevation(latitude, longitude, middle) > SUNSET) == up:
                    start = middle
                else:
                    end = middle
            return up, int(math.ceil(end))
        start = end
    return up, None
