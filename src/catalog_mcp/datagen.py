"""Deterministic synthetic data for a small Romanian online shop.

The same seed always produces exactly the same rows, so tests can assert on numbers. A few
patterns are planted on purpose, so an assistant exploring the data has something real to find:

* Black Friday (the second Friday of November) brings a spike in orders and deeper price cuts.
* Fashion has a much higher return rate than the other categories.
* The mobile app's share of orders grows steadily over the period.
* Orders paid cash on delivery are cancelled more often than orders paid by card.
* The shop grows by roughly 25% a year.

Customers get a name, an email and a phone number so the build has real personal data to strip.
Those fields never leave memory: the build only writes the columns the catalog publishes.
"""

from __future__ import annotations

import math
import random
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import accumulate
from typing import Any

START = date(2025, 1, 1)
END = date(2026, 11, 30)
Row = dict[str, Any]

# City -> relative share of customers, roughly following population.
CITIES = {
    "București": 22, "Cluj-Napoca": 8, "Timișoara": 8, "Iași": 8, "Constanța": 6, "Craiova": 6,
    "Brașov": 6, "Galați": 5, "Ploiești": 4, "Oradea": 4, "Sibiu": 4, "Arad": 3, "Bacău": 3,
    "Pitești": 3, "Târgu Mureș": 3, "Suceava": 3,
}  # fmt: skip

FIRST_NAMES = [
    "Andrei", "Alexandru", "Mihai", "Ioana", "Maria", "Elena", "Ana", "Bogdan", "Cristina", "Daniel",
    "Gabriel", "Laura", "Radu", "Diana", "Vlad", "Andreea", "Florin", "Raluca", "Ștefan", "Irina",
]  # fmt: skip
LAST_NAMES = [
    "Popescu", "Ionescu", "Popa", "Dumitru", "Stan", "Stoica", "Gheorghe", "Matei", "Ciobanu",
    "Rusu", "Munteanu", "Moldovan", "Lazăr", "Florea", "Mureșan", "Toma", "Constantin", "Pop",
]  # fmt: skip


@dataclass(frozen=True)
class Category:
    price_range: tuple[int, int]  # list price in RON
    weight: float  # share of order lines on an ordinary day
    black_friday_boost: float  # how much more popular the category gets around Black Friday
    return_rate: float  # chance that an order containing it is sent back
    nouns: tuple[str, ...]
    brands: tuple[str, ...]  # fictional


CATEGORIES = {
    "Laptops": Category((1800, 9000), 6, 2.2, 0.04, ("Laptop", "Ultrabook"),
                        ("Voltix", "Nordline", "Kestrel", "Arcbyte")),
    "Phones": Category((700, 6500), 10, 2.0, 0.05, ("Smartphone",),
                       ("Lumio", "Voltix", "Kairo", "Novaphone")),
    "TV & Audio": Category((150, 8000), 7, 2.4, 0.04, ("Smart TV", "Soundbar", "Headphones", "Speaker"),
                           ("Sonora", "Vistel", "Lumio", "Brightwave")),
    "Home Appliances": Category((150, 5000), 8, 1.7, 0.03,
                                ("Washing Machine", "Fridge", "Vacuum Cleaner", "Air Fryer", "Dishwasher"),
                                ("Casalux", "Frigora", "Domestra", "Aerion")),
    "Gaming": Category((90, 3500), 5, 1.8, 0.04, ("Console", "Controller", "Gaming Mouse", "Gaming Headset"),
                       ("Pixelforge", "Kestrel", "Rampart")),
    "Books": Category((25, 160), 12, 0.9, 0.02, ("Novel", "Cookbook", "Travel Guide", "Children's Book"),
                      ("Inkwell Press", "Pagina Verde", "Northpage")),
    "Fashion": Category((40, 700), 14, 1.2, 0.20, ("Jacket", "Sneakers", "Dress", "Jeans", "T-shirt"),
                        ("Urbanica", "Vela", "Moda Sud")),
    "Sports & Outdoors": Category((40, 2800), 8, 1.1, 0.05, ("Bike", "Tent", "Running Shoes", "Dumbbell Set"),
                                  ("Trailmark", "Vitalo", "Peakline")),
    "Toys": Category((30, 700), 9, 1.5, 0.03, ("Building Set", "Board Game", "Doll", "RC Car"),
                     ("Blokko", "Tinytown", "Jucăria Veselă")),
    "Beauty": Category((20, 450), 11, 1.0, 0.03, ("Perfume", "Face Cream", "Hair Dryer", "Shampoo"),
                       ("Florelle", "Aquaviva", "Puravia")),
}  # fmt: skip

# Relative order volume by weekday (Monday first) and by hour of the day.
WEEKDAY_FACTOR = (1.1, 1.0, 1.0, 0.95, 0.95, 0.9, 1.15)
HOUR_WEIGHTS = (1, 0.5, 0.3, 0.2, 0.2, 0.3, 0.6, 1, 1.5, 2, 2.2, 2.3, 2.4, 2.3, 2.2, 2.2, 2.4, 2.8, 3.4, 4,
                4.2, 3.8, 3, 2)  # fmt: skip


@dataclass(frozen=True)
class Dataset:
    customers: list[Row]
    products: list[Row]
    orders: list[Row]
    order_items: list[Row]

    def tables(self) -> dict[str, list[Row]]:
        """Rows keyed by the warehouse table they belong to."""
        return {
            "dim_customers": self.customers,
            "dim_products": self.products,
            "fact_orders": self.orders,
            "fact_order_items": self.order_items,
        }


def black_friday(year: int) -> date:
    """Romanian shops hold Black Friday on the second Friday of November."""
    first = date(year, 11, 1)
    first_friday = first + timedelta(days=(4 - first.weekday()) % 7)
    return first_friday + timedelta(days=7)


def generate(seed: int = 42, n_customers: int = 6_000, products_per_category: int = 40) -> Dataset:
    rng = random.Random(seed)
    products = _products(rng, products_per_category)
    customers = _customers(rng, n_customers)
    orders, items = _orders(rng, customers, products)
    return Dataset(customers=customers, products=products, orders=orders, order_items=items)


def _price(rng: random.Random, low: int, high: int) -> float:
    # Log-uniform, so cheap and expensive products are both common, then rounded to x.99.
    value = math.exp(rng.uniform(math.log(low), math.log(high)))
    return math.floor(value) + 0.99


def _random_date(rng: random.Random, start: date, end: date, skew: float = 1.0) -> date:
    # skew < 1 pushes dates towards `end`, which makes recent sign-ups more common.
    span = (end - start).days
    return start + timedelta(days=int(span * rng.random() ** skew))


def _products(rng: random.Random, per_category: int) -> list[Row]:
    products: list[Row] = []
    for category, spec in CATEGORIES.items():
        for _ in range(per_category):
            brand = rng.choice(spec.brands)
            model = (
                f"{rng.choice('ASXZPQ')}{rng.randint(2, 99)}{rng.choice(['', '', ' Pro', ' Plus', ' Lite'])}"
            )
            launched = (
                _random_date(rng, date(2021, 1, 1), date(2024, 12, 31))
                if rng.random() < 0.85
                else _random_date(rng, START, date(2026, 9, 30))
            )
            products.append(
                {
                    "product_id": 10_000 + len(products) + 1,
                    "product_name": f"{brand} {rng.choice(spec.nouns)} {model}",
                    "category": category,
                    "brand": brand,
                    "list_price": _price(rng, *spec.price_range),
                    "launched_on": launched,
                }
            )
    return products


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def _customers(rng: random.Random, count: int) -> list[Row]:
    cities, city_weights = list(CITIES), list(CITIES.values())
    customers = []
    for index in range(count):
        first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
        customers.append(
            {
                "customer_id": index + 1,
                "full_name": f"{first} {last}",
                "email": f"{_ascii(first)}.{_ascii(last)}{index + 1}@example.com",
                "phone": f"07{rng.randint(20, 99)}{rng.randint(0, 999_999):06d}",
                "city": rng.choices(cities, city_weights)[0],
                "segment": "premium" if rng.random() < 0.15 else "standard",
                "signup_date": _random_date(rng, date(2022, 1, 1), END, skew=0.7),
            }
        )
    return customers


def _orders(rng: random.Random, customers: list[Row], products: list[Row]) -> tuple[list[Row], list[Row]]:
    # Customers sorted by sign-up date, so the ones allowed to order on a given day are a prefix.
    by_signup = sorted(customers, key=lambda customer: customer["signup_date"])
    signup_dates = [customer["signup_date"] for customer in by_signup]
    customer_weights = list(accumulate(3.0 if c["segment"] == "premium" else 1.0 for c in by_signup))

    # Products per category, sorted by launch date for the same reason.
    catalogue: dict[str, list[Row]] = {name: [] for name in CATEGORIES}
    for product in sorted(products, key=lambda product: product["launched_on"]):
        catalogue[product["category"]].append(product)
    launch_dates = {name: [p["launched_on"] for p in rows] for name, rows in catalogue.items()}

    black_fridays = {black_friday(year) for year in range(START.year, END.year + 1)}
    total_days = (END - START).days
    orders: list[Row] = []
    items: list[Row] = []

    day = START
    while day <= END:
        progress = (day - START).days / total_days
        nearest_bf = min(abs((day - bf).days) for bf in black_fridays)
        season = _season(day, nearest_bf)
        expected = 75 * 1.25 ** ((day - START).days / 365) * season * WEEKDAY_FACTOR[day.weekday()]
        n_orders = max(0, round(rng.gauss(expected, math.sqrt(expected))))
        eligible = bisect_right(signup_dates, day)
        if eligible == 0:
            day += timedelta(days=1)
            continue
        buyers = rng.choices(by_signup[:eligible], cum_weights=customer_weights[:eligible], k=n_orders)

        bf_week = nearest_bf <= 3
        category_names = list(CATEGORIES)
        category_weights = [
            spec.weight * (spec.black_friday_boost if bf_week else 1.0) for spec in CATEGORIES.values()
        ]
        for customer in buyers:
            order_id = 1_000_000 + len(orders) + 1
            channel = "app" if rng.random() < 0.45 + 0.17 * progress else "web"
            payment = rng.choices(["card", "cash_on_delivery", "bank_transfer"], [58, 32, 10])[0]

            lines = []
            n_lines = rng.choices([1, 2, 3, 4], [55, 25, 12, 8])[0]
            for line_number in range(1, n_lines + 1):
                category = rng.choices(category_names, category_weights)[0]
                available = bisect_right(launch_dates[category], day)
                if available == 0:
                    continue
                product = rng.choice(catalogue[category][:available])
                multi = category in ("Books", "Beauty")
                quantity = rng.choices([1, 2, 3], [70, 20, 10] if multi else [85, 11, 4])[0]
                unit_price = round(product["list_price"] * (1 - _price_cut(rng, nearest_bf)), 2)
                lines.append(
                    {
                        "order_id": order_id,
                        "line_number": line_number,
                        "product_id": product["product_id"],
                        "quantity": quantity,
                        "unit_price": unit_price,
                        "discount_amount": 0.0,
                        "_category": category,
                    }
                )
            if not lines:
                continue
            for number, line in enumerate(lines, start=1):
                line["line_number"] = number

            if rng.random() < 0.08:  # voucher on the first line, at most half of its value
                first_line = lines[0]
                voucher = rng.choice([20, 30, 50, 100])
                first_line["discount_amount"] = round(
                    min(voucher, first_line["quantity"] * first_line["unit_price"] / 2), 2
                )

            gross = sum(line["quantity"] * line["unit_price"] for line in lines)
            cancel_chance = {"card": 0.03, "cash_on_delivery": 0.08, "bank_transfer": 0.04}[payment]
            if rng.random() < cancel_chance:
                status = "cancelled"
            elif rng.random() < max(CATEGORIES[line["_category"]].return_rate for line in lines):
                status = "returned"
            else:
                status = "delivered"

            hour = rng.choices(range(24), HOUR_WEIGHTS)[0]
            placed_at = datetime.combine(day, time(hour, rng.randrange(60), rng.randrange(60)))
            free_shipping = customer["segment"] == "premium" or gross >= 250
            orders.append(
                {
                    "order_id": order_id,
                    "customer_id": customer["customer_id"],
                    "order_ts": placed_at,
                    "order_date": day,
                    "channel": channel,
                    "payment_method": payment,
                    "status": status,
                    "shipping_fee": 0.0 if free_shipping else 19.99,
                }
            )
            for line in lines:
                del line["_category"]
                items.append(line)
        day += timedelta(days=1)
    return orders, items


def _season(day: date, days_from_black_friday: int) -> float:
    if days_from_black_friday == 0:
        factor = 6.0
    elif days_from_black_friday <= 3:
        factor = 2.0
    else:
        factor = 1.0
    if day.month == 12 and day.day <= 20:
        factor *= 1.6
    elif day.month in (7, 8):
        factor *= 0.85
    elif day.month == 1:
        factor *= 0.9
    return factor


def _price_cut(rng: random.Random, days_from_black_friday: int) -> float:
    if days_from_black_friday == 0 and rng.random() < 0.8:
        return rng.uniform(0.15, 0.35)
    if days_from_black_friday <= 3 and rng.random() < 0.5:
        return rng.uniform(0.10, 0.30)
    if rng.random() < 0.15:
        return rng.uniform(0.03, 0.12)
    return 0.0
