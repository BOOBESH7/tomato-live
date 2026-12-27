import math


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlng / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_eta_seconds(rider_lat: float, rider_lng: float, destination_lat: float, destination_lng: float) -> int:
    distance = haversine_km(rider_lat, rider_lng, destination_lat, destination_lng)
    return max(60, int(distance / 28 * 3600))
