"""Read-only Nuitée catalog and availability adapter."""
import json
import os
import re
import sqlite3
import time
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import httpx

BASE = "https://api.liteapi.travel/v3.0"
KNOWN_LOCATIONS = {
    "carmel": ("Carmel", (36.45, 36.65, -122.0, -121.75)),
    "carmel-by-the-sea": ("Carmel", (36.45, 36.65, -122.0, -121.75)),
    "santa cruz": ("Santa Cruz", (36.85, 37.15, -122.18, -121.85)),
}


def money(value, currency):
    amount = value.get("amount")
    if value.get("currency") == currency and type(amount) in (int, float) and 0 <= amount < float("inf"):
        return amount
    return None


def positive_price(value, currency):
    amount = money(value, currency)
    return amount if amount and amount > 0 else None


def valid_photo(url):
    return url if isinstance(url, str) and url.startswith("https://") else None


def quote(hotel, offer, arrival, nights, layout, currency):
    rates = offer.get("rates") or []
    if any(type(rate.get("occupancyNumber")) is not int for rate in rates):
        return None
    actual = sorted((rate["occupancyNumber"], rate.get("adultCount"), rate.get("childCount"))
                    for rate in rates)
    expected = [(index, room["adults"], len(room["child_ages"])) for index, room in enumerate(layout, 1)]
    total = positive_price(offer.get("offerRetailRate") or {}, currency)
    if not total or not offer.get("offerId") or actual != expected:
        return None
    fees = []
    cancellation = []
    names = []
    for rate in sorted(rates, key=lambda value: value["occupancyNumber"]):
        prices = rate.get("retailRate") or {}
        if not any(positive_price(value, currency) for value in prices.get("total") or []):
            return None
        for fee in prices.get("taxesAndFees") or []:
            if fee.get("included") is False:
                fees.append({"room": rate["occupancyNumber"], "label": fee.get("description") or "Supplier fee",
                             "amount": fee.get("amount"), "currency": fee.get("currency")})
        policy = rate.get("cancellationPolicies") or {}
        cancellation.append({"tag": policy.get("refundableTag"), "rules": policy.get("cancelPolicyInfos") or [],
                             "remarks": policy.get("hotelRemarks") or []})
        names.append(rate.get("name") or "Supplier room")
    known_fees = [money(fee, currency) for fee in fees]
    all_known = all(amount is not None for amount in known_fees)
    return {"hotel_id": hotel["id"], "check_in": arrival,
            "check_out": str(date.fromisoformat(arrival) + timedelta(days=nights)),
            "nights": nights, "rooms": layout, "room_names": names, "currency": currency,
            "price": total, "fees": fees, "known_total": round(total + sum(known_fees), 2) if all_known else None,
            "cancellation": cancellation, "board": [rate.get("boardType") or rate.get("boardTypeCode")
                for rate in sorted(rates, key=lambda value: value["occupancyNumber"])], "matched_at": time.time()}


class SupplierError(RuntimeError):
    pass


class Nuitee:
    def __init__(self, database):
        self.database = database
        self.throttle_lock = threading.Lock()
        self.blocked_until = 0.0
        self.catalog_workers = ThreadPoolExecutor(4)
        self.client = httpx.Client(timeout=12, limits=httpx.Limits(max_connections=12, max_keepalive_connections=12))
        with sqlite3.connect(database) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS catalog (key TEXT PRIMARY KEY, seen REAL, data TEXT)")

    def fetch(self, path, params=None, payload=None):
        with self.throttle_lock:
            if time.monotonic() < self.blocked_until:
                raise SupplierError("Supplier is throttling requests.")
        key = os.environ.get("NUITEE_PRODUCTION_API_KEY")
        if not key:
            raise SupplierError("Production supplier credential is unavailable.")
        try:
            response = self.client.request("POST" if payload else "GET", BASE + path, params=params,
                                           json=payload, headers={"X-API-Key": key})
        except httpx.HTTPError:
            raise SupplierError("Supplier connection timed out or failed.") from None
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            with self.throttle_lock:
                self.blocked_until = max(self.blocked_until, time.monotonic() + (int(retry_after) if retry_after.isdigit() else 60))
            raise SupplierError("Supplier is throttling requests.")
        if response.status_code != 200:
            raise SupplierError(f"Supplier returned HTTP {response.status_code}.")
        try:
            data = response.json()
        except ValueError:
            raise SupplierError("Supplier returned invalid JSON.") from None
        error = data.get("error")
        if error and error.get("code") != 2001:
            raise SupplierError("Supplier could not complete this request.")
        return data.get("data") or []

    def cached(self, key, path, params=None):
        with sqlite3.connect(self.database) as connection:
            row = connection.execute("SELECT seen,data FROM catalog WHERE key=?", (key,)).fetchone()
        if row and time.time() - row[0] < 86400:
            return json.loads(row[1])
        try:
            data = self.fetch(path, params)
        except SupplierError:
            if row:
                return json.loads(row[1])
            raise
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT OR REPLACE INTO catalog VALUES (?,?,?)", (key, time.time(), json.dumps(data)))
        return data

    def properties(self, destination):
        city, _, country = destination.partition(",")
        country = country.strip().upper() or "US"
        if not re.fullmatch("[A-Z]{2}", country):
            raise SupplierError("Use a city followed by a two-letter country code, such as Napa, US.")
        city = city.strip()
        lookup, bounds = KNOWN_LOCATIONS.get(city.casefold(), (city, None)) if country == "US" else (city, None)
        facilities_job = self.catalog_workers.submit(self.cached, "facilities", "/data/facilities")
        rows = self.cached(f"city:{country}:{lookup.casefold()}", "/data/hotels",
                           {"countryCode": country, "cityName": lookup, "limit": 500})
        facilities = facilities_job.result()
        names = {str(item.get("facility_id", item.get("facilityId", item.get("id")))): item.get("facility", item.get("name"))
                 for item in facilities}
        hotels = []
        for row in rows:
            lat, lon = row.get("latitude"), row.get("longitude")
            if row.get("deletedAt") or not row.get("id") or not row.get("name"):
                continue
            if bounds and (lat is None or lon is None or
                           not (bounds[0] <= lat <= bounds[1] and bounds[2] <= lon <= bounds[3])):
                continue
            hotels.append({"id": row["id"], "name": row["name"], "city": row.get("city") or city,
                           "address": row.get("address"), "description": row.get("hotelDescription") or "",
                           "photo": valid_photo(row.get("main_photo")) or valid_photo(row.get("thumbnail")),
                           "latitude": lat, "longitude": lon, "type": row.get("hotelTypeId"),
                           "stars": row.get("stars"), "rating": row.get("rating"),
                           "amenities": sorted({names[str(i)] for i in row.get("facilityIds") or []
                                                if isinstance(names.get(str(i)), str)})})
        return hotels

    def rates(self, hotels, arrival, nights, layout, currency, nationality):
        if not 0 < len(hotels) <= 20:
            raise ValueError("Rate batches require 1–20 hotels.")
        checkout = str(date.fromisoformat(arrival) + timedelta(days=nights))
        data = self.fetch("/hotels/rates", payload={
            "hotelIds": [hotel["id"] for hotel in hotels], "checkin": arrival, "checkout": checkout,
            "occupancies": [{"adults": room["adults"], "children": room["child_ages"]} for room in layout],
            "guestNationality": nationality, "currency": currency, "roomMapping": True,
            "maxRatesPerHotel": 3, "limit": len(hotels), "timeout": 4,
        })
        index = {hotel["id"]: hotel for hotel in hotels}
        for result in data:
            hotel = index.get(result.get("hotelId"))
            if hotel:
                for offer in result.get("roomTypes") or []:
                    price = quote(hotel, offer, arrival, nights, layout, currency)
                    if price:
                        yield hotel, price


def rank(hotels, hard, soft, inferred):
    required = {str(item).casefold() for item in hard.get("amenities", [])}
    liked = Counter(str(item).casefold() for item in soft.get("amenities", []))
    liked.update(inferred.get("amenities", {}))
    keywords = [word.casefold() for word in soft.get("hotel_keywords", [])]
    minimum = hard.get("min_stars")
    preferred = soft.get("min_stars")
    pool = []
    for hotel in hotels:
        stars = hotel["stars"]
        available = {item.casefold() for item in hotel["amenities"]}
        if minimum is not None and (not stars or stars < minimum) or not required <= available:
            continue
        matched = [item for item in hotel["amenities"] if liked[item.casefold()] > 0]
        score = sum(liked[item] for item in available) + (hotel["rating"] or 0) / 4
        haystack = (hotel["name"] + " " + hotel["description"]).casefold()
        score += sum(0.5 for word in keywords if word in haystack)
        score += (0.6 if hotel["photo"] else 0) + (0.6 if preferred and stars and stars >= preferred else 0)
        pool.append((score, hotel, matched))
    picks = []
    types = Counter()
    while pool:
        pick = max(range(len(pool)), key=lambda i: pool[i][0] - 0.35 * types[pool[i][1]["type"]])
        _, hotel, matched = pool.pop(pick)
        types[hotel["type"]] += 1
        hotel = dict(hotel)
        reasons = [f"Offers {', '.join(matched[:3])}"] if matched else []
        if minimum and hotel["stars"]:
            reasons.append(f"Meets your {minimum:g}-star minimum")
        elif preferred and hotel["stars"] and hotel["stars"] >= preferred:
            reasons.append(f"Meets your {preferred:g}-star preference")
        hotel["why"] = ". ".join(reasons) or "Fits your destination and returned a priced offer for your party."
        picks.append(hotel)
    return picks
