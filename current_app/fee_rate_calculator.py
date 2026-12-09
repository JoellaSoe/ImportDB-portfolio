from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


# ----------------------------
# 1) Unit conversion to cm + g
# ----------------------------

LENGTH_TO_CM = {
    "cm": 1.0, "centimeter": 1.0, "centimeters": 1.0,
    "mm": 0.1, "millimeter": 0.1, "millimeters": 0.1,
    "dm": 10.0, "decimeter": 10.0, "decimeters": 10.0,
    "m": 100.0, "meter": 100.0, "meters": 100.0,
    "in": 2.54, "inch": 2.54, "inches": 2.54,
    "ft": 30.48, "foot": 30.48, "feet": 30.48,
}

WEIGHT_TO_G = {
    "g": 1.0, "gram": 1.0, "grams": 1.0,
    "oz": 28.3495231, "ounce": 28.3495231, "ounces": 28.3495231,
    "lb": 453.59237, "lbs": 453.59237, "pound": 453.59237, "pounds": 453.59237,
}

# --- Currency normalization ---
SEK_TO_EUR = 0.085  # deliberately euro-favoured

def normalize_fee_to_eur(market: str, fee: float) -> float:
    if market.upper() == "SE":
        return round(fee * SEK_TO_EUR, 4)
    return fee


def to_cm(value: float, unit: str) -> float:
    if unit is None:
        raise ValueError("Length unit is None")
    u = unit.strip().lower()
    if u not in LENGTH_TO_CM:
        raise ValueError(f"Unknown length unit: {unit}")
    return float(value) * LENGTH_TO_CM[u]


def to_g(value: float, unit: str) -> float:
    if unit is None:
        raise ValueError("Weight unit is None")
    u = unit.strip().lower()
    if u not in WEIGHT_TO_G:
        raise ValueError(f"Unknown weight unit: {unit}")
    return float(value) * WEIGHT_TO_G[u]


# ------------------------------------------
# 2) Rate card structure (fill with your data)
# ------------------------------------------

@dataclass(frozen=True)
class RateRow:
    # max bracket: weight_g <= max_g
    max_g: Optional[int] = None
    fees_by_market: Optional[Dict[str, float]] = None

    # increment row: weight_g > base_g
    base_g: Optional[int] = None
    per_kg_add_by_market: Optional[Dict[str, float]] = None


@dataclass(frozen=True)
class SizeTier:
    name: str
    # Dimension limits in cm for that tier (use the table definitions)
    max_longest_cm: float
    max_mid_cm: float
    max_short_cm: float
    max_thickness_cm: Optional[float] = None  # envelopes sometimes have thickness rules

    # Weight limits (if your table uses them). If not used for tier selection, set None.
    max_unit_weight_g: Optional[float] = None
    max_dim_weight_g: Optional[float] = None

    rows: Tuple[RateRow, ...] = ()


LOW_PRICE_THRESHOLDS = {
    "UK": 20.0,
    "DE": 20.0,
    "FR": 20.0,
    "IT": 20.0,
    "ES": 20.0,
    "NL": 20.0,
    "BE": 20.0,
    "SE": 230.0,
    "PL": 85.0,
}

LOW_PRICE_RATE_CARD: Tuple[SizeTier, ...] = (
    SizeTier(
        name="Light envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=2.5,
        rows=(
            RateRow(max_g=20, fees_by_market={"UK": 1.46, "DE": 1.87, "FR": 2.24, "IT": 2.64, "ES": 2.15, "NL": 1.89, "SE": 28.23, "PL": 1.58, "BE": 1.69}),
            RateRow(max_g=40, fees_by_market={"UK": 1.50, "DE": 1.90, "FR": 2.26, "IT": 2.65, "ES": 2.21, "NL": 1.93, "SE": 28.40, "PL": 1.59, "BE": 1.72}),
            RateRow(max_g=60, fees_by_market={"UK": 1.52, "DE": 1.92, "FR": 2.27, "IT": 2.67, "ES": 2.23, "NL": 1.94, "SE": 28.42, "PL": 1.60, "BE": 1.73}),
            RateRow(max_g=80, fees_by_market={"UK": 1.67, "DE": 2.06, "FR": 2.79, "IT": 2.79, "ES": 2.55, "NL": 2.01, "SE": 29.72, "PL": 1.62, "BE": 1.77}),
            RateRow(max_g=100, fees_by_market={"UK": 1.70, "DE": 2.09, "FR": 2.81, "IT": 2.81, "ES": 2.59, "NL": 2.04, "SE": 29.88, "PL": 1.63, "BE": 1.81}),
        ),
    ),
    SizeTier(
        name="Standard envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=2.5,
        rows=(
            RateRow(max_g=210, fees_by_market={"UK": 1.73, "DE": 2.12, "FR": 2.81, "IT": 2.81, "ES": 2.61, "NL": 2.09, "SE": 30.49, "PL": 1.64, "BE": 1.93}),
            RateRow(max_g=460, fees_by_market={"UK": 1.87, "DE": 2.28, "FR": 3.31, "IT": 3.04, "ES": 2.85, "NL": 2.18, "SE": 35.38, "PL": 1.73, "BE": 2.07}),
        ),
    ),
    SizeTier(
        name="Large envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=4.0,
        rows=(
            RateRow(max_g=960, fees_by_market={"UK": 2.42, "DE": 2.65, "FR": 3.96, "IT": 3.35, "ES": 3.00, "NL": 2.79, "SE": 36.84, "PL": 1.79, "BE": 2.57}),
        ),
    ),
    SizeTier(
        name="Extra-large envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=6.0,
        rows=(
            RateRow(max_g=960, fees_by_market={"UK": 2.65, "DE": 3.04, "FR": 4.31, "IT": 3.59, "ES": 3.23, "NL": 3.12, "SE": 39.80, "PL": 1.81, "BE": 2.85}),
        ),
    ),
    SizeTier(
        name="Small parcel",
        max_longest_cm=35.0,
        max_mid_cm=25.0,
        max_short_cm=12.0,
        rows=(
            RateRow(max_g=150, fees_by_market={"UK": 2.67, "DE": 3.04, "FR": 4.31, "IT": 3.59, "ES": 3.23, "NL": 3.13, "SE": 41.23, "PL": 1.81, "BE": 2.64}),
            RateRow(max_g=400, fees_by_market={"UK": 2.70, "DE": 3.25, "FR": 4.71, "IT": 3.91, "ES": 3.46, "NL": 3.17, "SE": 43.31, "PL": 1.86, "BE": 2.96}),
        ),
    ),
)


RATE_CARD: Tuple[SizeTier, ...] = (
    SizeTier(
        name="Light envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=2.5,
        rows=(
            RateRow(max_g=20, fees_by_market={"UK": 1.83, "DE": 2.33, "FR": 2.75, "IT": 3.23, "ES": 2.77, "NL": 2.23, "SE": 32.87, "PL": 2.9, "BE": 2.21}),
            RateRow(max_g=40, fees_by_market={"UK": 1.87, "DE": 2.37, "FR": 2.76, "IT": 3.26, "ES": 2.84, "NL": 2.27, "SE": 33.04, "PL": 2.91, "BE": 2.26}),
            RateRow(max_g=60, fees_by_market={"UK": 1.89, "DE": 2.39, "FR": 2.78, "IT": 3.28, "ES": 2.87, "NL": 2.28, "SE": 33.08, "PL": 2.92, "BE": 2.27}),
            RateRow(max_g=80, fees_by_market={"UK": 2.07, "DE": 2.52, "FR": 3.3, "IT": 3.39, "ES": 3.21, "NL": 2.37, "SE": 34.28, "PL": 2.99, "BE": 2.36}),
            RateRow(max_g=100, fees_by_market={"UK": 2.08, "DE": 2.54, "FR": 3.32, "IT": 3.41, "ES": 3.23, "NL": 2.39, "SE": 34.38, "PL": 3.0, "BE": 2.38}),
        ),
    ),
    SizeTier(
        name="Standard envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=2.5,
        rows=(
            RateRow(max_g=210, fees_by_market={"UK": 2.1, "DE": 2.57, "FR": 3.33, "IT": 3.45, "ES": 3.26, "NL": 2.43, "SE": 34.42, "PL": 3.02, "BE": 2.42}),
            RateRow(max_g=460, fees_by_market={"UK": 2.16, "DE": 2.68, "FR": 3.77, "IT": 3.64, "ES": 3.45, "NL": 2.52, "SE": 39.87, "PL": 3.22, "BE": 2.51}),
        ),
    ),
    SizeTier(
        name="Large envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=4.0,
        rows=(
            RateRow(max_g=960, fees_by_market={"UK": 2.72, "DE": 3.04, "FR": 4.39, "IT": 3.94, "ES": 3.6, "NL": 3.13, "SE": 41.33, "PL": 3.35, "BE": 3.11}),
        ),
    ),
    SizeTier(
        name="Extra-large envelope",
        max_longest_cm=33.0,
        max_mid_cm=23.0,
        max_short_cm=6.0,
        rows=(
            RateRow(max_g=960, fees_by_market={"UK": 2.94, "DE": 3.42, "FR": 4.72, "IT": 4.17, "ES": 3.85, "NL": 3.46, "SE": 44.5, "PL": 3.44, "BE": 3.42}),
        ),
    ),
    SizeTier(
        name="Small parcel",
        max_longest_cm=35.0,
        max_mid_cm=25.0,
        max_short_cm=12.0,
        rows=(
            RateRow(max_g=150, fees_by_market={"UK": 2.91, "DE": 3.38, "FR": 4.56, "IT": 4.13, "ES": 3.52, "NL": 3.47, "SE": 44.62, "PL": 3.44, "BE": 3.28}),
            RateRow(max_g=400, fees_by_market={"UK": 3.0, "DE": 3.4, "FR": 5.07, "IT": 4.54, "ES": 3.74, "NL": 3.51, "SE": 46.31, "PL": 3.5, "BE": 3.55}),
            RateRow(max_g=900, fees_by_market={"UK": 3.04, "DE": 3.67, "FR": 5.79, "IT": 4.95, "ES": 3.95, "NL": 4.03, "SE": 46.94, "PL": 3.54, "BE": 4.04}),
            RateRow(max_g=1400, fees_by_market={"UK": 3.05, "DE": 4.29, "FR": 5.87, "IT": 5.51, "ES": 4.21, "NL": 4.5, "SE": 51.1, "PL": 3.59, "BE": 4.51}),
            RateRow(max_g=1900, fees_by_market={"UK": 3.25, "DE": 4.49, "FR": 6.1, "IT": 5.81, "ES": 4.27, "NL": 4.82, "SE": 52.71, "PL": 3.63, "BE": 4.83}),
            RateRow(max_g=3900, fees_by_market={"UK": 5.1, "DE": 5.57, "FR": 9.1, "IT": 6.93, "ES": 5.5, "NL": 5.9, "SE": 62.12, "PL": 3.67, "BE": 6.26}),
        ),
    ),
    SizeTier(
        name="Standard parcel",
        max_longest_cm=45.0,
        max_mid_cm=34.0,
        max_short_cm=26.0,
        rows=(
            RateRow(max_g=150, fees_by_market={"UK": 2.94, "DE": 3.39, "FR": 4.58, "IT": 4.29, "ES": 3.55, "NL": 3.48, "SE": 47.65, "PL": 3.48, "BE": 3.46}),
            RateRow(max_g=400, fees_by_market={"UK": 3.01, "DE": 3.78, "FR": 5.4, "IT": 4.7, "ES": 4.05, "NL": 3.8, "SE": 50.51, "PL": 3.54, "BE": 3.85}),
            RateRow(max_g=900, fees_by_market={"UK": 3.06, "DE": 3.9, "FR": 6.28, "IT": 5.15, "ES": 4.45, "NL": 4.23, "SE": 50.63, "PL": 3.61, "BE": 4.39}),
            RateRow(max_g=1400, fees_by_market={"UK": 3.26, "DE": 4.54, "FR": 6.41, "IT": 5.81, "ES": 4.85, "NL": 4.93, "SE": 56.79, "PL": 3.69, "BE": 4.99}),
            RateRow(max_g=1900, fees_by_market={"UK": 3.48, "DE": 4.97, "FR": 6.84, "IT": 6.05, "ES": 4.94, "NL": 5.4, "SE": 59.69, "PL": 3.78, "BE": 5.41}),
            RateRow(max_g=2900, fees_by_market={"UK": 4.73, "DE": 5.2, "FR": 9.36, "IT": 6.71, "ES": 4.98, "NL": 5.96, "SE": 63.39, "PL": 3.91, "BE": 6.27}),
            RateRow(max_g=3900, fees_by_market={"UK": 5.16, "DE": 5.67, "FR": 9.55, "IT": 6.96, "ES": 5.53, "NL": 5.99, "SE": 63.56, "PL": 3.96, "BE": 6.3}),
            RateRow(max_g=5900, fees_by_market={"UK": 5.19, "DE": 5.95, "FR": 9.67, "IT": 7.25, "ES": 7.02, "NL": 6.08, "SE": 67.89, "PL": 4.0, "BE": 6.54}),
            RateRow(max_g=8900, fees_by_market={"UK": 5.57, "DE": 6.41, "FR": 10.53, "IT": 8.04, "ES": 7.24, "NL": 6.39, "SE": 69.63, "PL": 4.04, "BE": 6.9}),
            RateRow(max_g=11900, fees_by_market={"UK": 5.77, "DE": 6.65, "FR": 11.03, "IT": 8.63, "ES": 7.85, "NL": 6.84, "SE": 85.31, "PL": 4.18, "BE": 7.36}),
        ),
    ),
    SizeTier(
        name="Small oversize",
        max_longest_cm=61.0,
        max_mid_cm=46.0,
        max_short_cm=46.0,
        rows=(
            RateRow(max_g=760, fees_by_market={"UK": 3.65, "DE": 4.79, "FR": 7.23, "IT": 7.39, "ES": 5.86, "NL": 7.02, "SE": 82.32, "PL": 4.13, "BE": 6.63}),
            RateRow(base_g=760, per_kg_add_by_market={"UK": 0.25, "DE": 0.48, "FR": 0.24, "IT": 0.12, "ES": 0.1, "NL": 0.07, "SE": 0.73, "PL": 0.03, "BE": 0.04}),
        ),
    ),
    SizeTier(
        name="Standard oversize light",
        max_longest_cm=101.0,
        max_mid_cm=60.0,
        max_short_cm=60.0,
        rows=(
            RateRow(max_g=760, fees_by_market={"UK": 4.67, "DE": 4.91, "FR": 7.61, "IT": 7.78, "ES": 6.91, "NL": 7.12, "SE": 82.59, "PL": 4.15, "BE": 6.66}),
            RateRow(base_g=760, per_kg_add_by_market={"UK": 0.24, "DE": 0.29, "FR": 0.38, "IT": 0.38, "ES": 0.47, "NL": 0.22, "SE": 3.1, "PL": 0.14, "BE": 0.23}),
        ),
    ),
    SizeTier(
        name="Standard oversize heavy",
        max_longest_cm=101.0,
        max_mid_cm=60.0,
        max_short_cm=60.0,
        rows=(
            RateRow(max_g=15760, fees_by_market={"UK": 8.28, "DE": 9.19, "FR": 13.0, "IT": 13.31, "ES": 13.5, "NL": 10.24, "SE": 129.09, "PL": 6.15, "BE": 10.15}),
            RateRow(base_g=15760, per_kg_add_by_market={"UK": 0.2, "DE": 0.14, "FR": 0.09, "IT": 0.18, "ES": 0.07, "NL": 0.22, "SE": 4.0, "PL": 0.15, "BE": 0.24}),
        ),
    ),
    SizeTier(
        name="Standard oversize large",
        max_longest_cm=120.0,
        max_mid_cm=60.0,
        max_short_cm=60.0,
        rows=(
            RateRow(max_g=760, fees_by_market={"UK": 6.2, "DE": 6.67, "FR": 9.07, "IT": 9.74, "ES": 7.88, "NL": 7.22, "SE": 83.09, "PL": 4.18, "BE": 6.69}),
            RateRow(base_g=760, per_kg_add_by_market={"UK": 0.16, "DE": 0.18, "FR": 0.23, "IT": 0.2, "ES": 0.28, "NL": 0.23, "SE": 4.0, "PL": 0.16, "BE": 0.29}),
        ),
    ),
    SizeTier(
        name="Bulky oversize",
        max_longest_cm=120.0,
        max_mid_cm=60.0,
        max_short_cm=60.0,
        rows=(
            RateRow(max_g=760, fees_by_market={"UK": 11.53, "DE": 9.78, "FR": 16.92, "IT": 11.13, "ES": 11.49, "NL": 9.96, "SE": 118.02, "PL": 6.27, "BE": 9.5}),
            RateRow(base_g=760, per_kg_add_by_market={"UK": 0.31, "DE": 0.36, "FR": 0.54, "IT": 0.38, "ES": 0.51, "NL": 0.32, "SE": 4.9, "PL": 0.16, "BE": 0.35}),
        ),
    ),
    SizeTier(
        name="Heavy oversize",
        max_longest_cm=0.0,
        max_mid_cm=0.0,
        max_short_cm=0.0,
        rows=(
            RateRow(max_g=31500, fees_by_market={"UK": 13.04, "DE": 13.0, "FR": 22.02, "IT": 16.85, "ES": 14.0, "NL": 16.22, "SE": 192.14, "PL": 10.21, "BE": 15.47}),
            RateRow(base_g=31500, per_kg_add_by_market={"UK": 0.9, "DE": 0.15, "FR": 0.18, "IT": 0.15, "ES": 0.12, "NL": 0.62, "SE": 9.49, "PL": 0.39, "BE": 0.68}),
        ),
    ),
    SizeTier(
        name="Special oversize",
        max_longest_cm=0.0,
        max_mid_cm=0.0,
        max_short_cm=0.0,
        rows=(
            RateRow(max_g=30000, fees_by_market={"UK": 16.22, "DE": 24.88, "FR": 19.91, "IT": 19.93}),
            RateRow(max_g=40000, fees_by_market={"UK": 17.24, "DE": 32.04, "FR": 22.11, "IT": 20.8}),
            RateRow(max_g=50000, fees_by_market={"UK": 34.38, "DE": 54.51, "FR": 29.53, "IT": 34.32}),
            RateRow(max_g=60000, fees_by_market={"UK": 42.04, "DE": 58.64, "FR": 30.11, "IT": 36.93}),
            RateRow(base_g=60000, per_kg_add_by_market={"UK": 0.35, "DE": 0.4, "FR": 0.6, "IT": 0.45}),
        ),
    ),
)


def qualifies_for_low_price(market: str, price_with_vat: Optional[float]) -> bool:
    if price_with_vat is None:
        return False

    m = (market or "").strip().upper()
    threshold = LOW_PRICE_THRESHOLDS.get(m)
    if threshold is None:
        return False

    try:
        return float(price_with_vat) <= float(threshold)
    except Exception:
        return False


def fee_for_price_aware(
    market: str,
    length_cm: float,
    width_cm: float,
    height_cm: float,
    weight_g: float,
    price_with_vat: Optional[float],
) -> Tuple[str, dict, float, str]:
    """
    Returns:
        tier_name, bracket, fee, program
    where program is 'low_price' or 'standard'
    """

    if qualifies_for_low_price(market, price_with_vat):
        try:
            tier, bracket, fee = fee_for(
                market=market,
                length_cm=length_cm,
                width_cm=width_cm,
                height_cm=height_cm,
                weight_g=weight_g,
                card=LOW_PRICE_RATE_CARD,
            )
            return tier, bracket, fee, "low_price"
        except Exception:
            # Price qualifies, but dimensions/weight do not fit the low-price card.
            # Fall back to standard FBA card.
            pass

    tier, bracket, fee = fee_for(
        market=market,
        length_cm=length_cm,
        width_cm=width_cm,
        height_cm=height_cm,
        weight_g=weight_g,
        card=RATE_CARD,
    )
    return tier, bracket, fee, "standard"
# ----------------------------
# 3) Tier + weight row selection
# ----------------------------

def normalize_dims_cm(length_cm: float, width_cm: float, height_cm: float) -> Tuple[float, float, float]:
    dims = sorted([length_cm, width_cm, height_cm], reverse=True)  # longest, mid, shortest
    return dims[0], dims[1], dims[2]


def find_size_tier(longest: float, mid: float, short: float, card: Tuple[SizeTier, ...]) -> SizeTier:
    for tier in card:
        if (longest <= tier.max_longest_cm and
            mid <= tier.max_mid_cm and
            short <= tier.max_short_cm):
            return tier
    raise ValueError(f"No matching size tier for dims (cm): {longest} x {mid} x {short}")





def find_rate_row(weight_g: float, tier: SizeTier) -> RateRow:
    # 1) Smallest max bracket that matches (weight_g <= max_g)
    best_max: Optional[RateRow] = None
    for row in tier.rows:
        if row.max_g is None:
            continue
        if weight_g <= row.max_g:
            if best_max is None or row.max_g < best_max.max_g:  # smallest matching max
                best_max = row
    if best_max is not None:
        return best_max

    # 2) Otherwise, use an increment row if weight_g > base_g (choose highest base_g)
    best_inc: Optional[RateRow] = None
    for row in tier.rows:
        if row.base_g is None:
            continue
        if weight_g > row.base_g:
            if best_inc is None or row.base_g > best_inc.base_g:
                best_inc = row
    if best_inc is not None:
        return best_inc

    raise ValueError(f"No matching weight row for weight_g={weight_g} in tier '{tier.name}'")


def fee_for(
    market: str,
    length_cm: float,
    width_cm: float,
    height_cm: float,
    weight_g: float,
    card: Tuple[SizeTier, ...],
) -> Tuple[str, dict, float]:
    import math

    longest, mid, short = normalize_dims_cm(length_cm, width_cm, height_cm)
    tier = find_size_tier(longest, mid, short, card)

    m = market.strip().upper()

    # 1) Try max bracket first (smallest matching max_g)
    max_row: Optional[RateRow] = None
    for row in tier.rows:
        if row.max_g is None:
            continue
        if weight_g <= row.max_g:
            if max_row is None or row.max_g < max_row.max_g:
                max_row = row

    if max_row is not None:
        if not max_row.fees_by_market or m not in max_row.fees_by_market or max_row.fees_by_market[m] is None:
            raise ValueError(f"Market '{market}' not available for tier '{tier.name}' row <= {max_row.max_g}g")
        fee = float(max_row.fees_by_market[m])
        bracket = {"type": "max", "max_g": int(max_row.max_g)}
        return tier.name, bracket, fee

    # 2) Otherwise, use increment row (highest base_g where weight_g > base_g)
    inc_row: Optional[RateRow] = None
    for row in tier.rows:
        if row.base_g is None:
            continue
        if weight_g > row.base_g:
            if inc_row is None or row.base_g > inc_row.base_g:
                inc_row = row

    if inc_row is None:
        raise ValueError(f"No matching weight row for weight_g={weight_g} in tier '{tier.name}'")

    if not inc_row.per_kg_add_by_market or m not in inc_row.per_kg_add_by_market or inc_row.per_kg_add_by_market[m] is None:
        raise ValueError(f"Market '{market}' not available for tier '{tier.name}' per-kg add at base_g={inc_row.base_g}g")

    base_g = int(inc_row.base_g)

    # Base fee MUST come from the max bracket with max_g == base_g
    base_fee_row: Optional[RateRow] = None
    for row in tier.rows:
        if row.max_g == base_g:
            base_fee_row = row
            break

    if base_fee_row is None or not base_fee_row.fees_by_market or m not in base_fee_row.fees_by_market or base_fee_row.fees_by_market[m] is None:
        raise ValueError(
            f"Tier '{tier.name}' has increment row base_g={base_g}g but is missing matching base max bracket fee (max_g == {base_g}) for market '{m}'"
        )

    base_fee = float(base_fee_row.fees_by_market[m])
    per_kg_add = float(inc_row.per_kg_add_by_market[m])

    extra_g = max(0.0, float(weight_g) - float(base_g))
    extra_steps = int(math.ceil(extra_g / 1000.0)) if extra_g > 0 else 0
    fee = base_fee + (extra_steps * per_kg_add)

    bracket = {
        "type": "base_plus_kg",
        "base_g": base_g,
        "per_kg_add": per_kg_add,
        "extra_steps": extra_steps,
    }
    return tier.name, bracket, float(fee)

# ----------------------------
# 4) Your calculator: return BOTH fees (Amazon + DB)
# ----------------------------

class FeeRateCalculator:
    def __init__(self, db_dimensions, amazon_dimensions):
        # Expecting: [L, W, H, Weight, unit_length, unit_weight]
        self.db_length, self.db_width, self.db_height, self.db_weight = db_dimensions[:4]
        self.az_length, self.az_width, self.az_height, self.az_weight, self.az_unit, self.az_unit_weight = amazon_dimensions

    def fees_for_market(self, market: str) -> Dict[str, object]:
        # DB values: assume they are already in cm + g (if not, add db units similarly)
        db_len_cm = float(self.db_length)
        db_w_cm = float(self.db_width)
        db_h_cm = float(self.db_height)
        db_g = float(self.db_weight)

        # Amazon values: convert to cm + g using provided units
        az_len_cm = to_cm(self.az_length, self.az_unit)
        az_w_cm = to_cm(self.az_width, self.az_unit)
        az_h_cm = to_cm(self.az_height, self.az_unit)
        az_g = to_g(self.az_weight, self.az_unit_weight)

        az_tier, az_bracket_g, az_fee = fee_for(market, az_len_cm, az_w_cm, az_h_cm, az_g, RATE_CARD)
        db_tier, db_bracket_g, db_fee = fee_for(market, db_len_cm, db_w_cm, db_h_cm, db_g, RATE_CARD)

        return {
            "market": market.upper(),
            "amazon": {
                "tier": az_tier,
                "weight_g": az_g,
                "bracket_max_g": az_bracket_g,
                "fee": az_fee,
                "dims_cm": (az_len_cm, az_w_cm, az_h_cm),
            },
            "db": {
                "tier": db_tier,
                "weight_g": db_g,
                "bracket_max_g": db_bracket_g,
                "fee": db_fee,
                "dims_cm": (db_len_cm, db_w_cm, db_h_cm),
            },
            "delta_fee": az_fee - db_fee,
        }


def audit_fee_differences(raw_rows: list[dict], marketplaces: list[dict]) -> dict:
    import logging

    logger = logging.getLogger(__name__)

    rows_in = raw_rows or []
    kept: list[dict] = []
    skipped_errors = 0

    skipped_reasons: dict[str, int] = {
        "unknown_marketplace_id": 0,
        "missing_asin": 0,
        "missing_our_dims": 0,
        "missing_amazon_dims": 0,
        "conversion_failed": 0,
        "missing_db_fees": 0,
        "db_fee_parse_failed": 0,
        "fee_lookup_failed": 0,
        "not_negative_impact": 0,
        "exception": 0,
    }

    def _skip(reason: str) -> None:
        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

    mp_code_by_id: dict[str, str] = {}
    for m in (marketplaces or []):
        mid = m.get("id")
        code = m.get("code")
        if mid and code:
            mp_code_by_id[str(mid)] = str(code)

    MAX_ROW_ERROR_LOGS = 50
    logged_row_errors = 0

    def _sorted_dims_desc(dims):
        try:
            a = [float(dims[0]), float(dims[1]), float(dims[2])]
            a.sort(reverse=True)
            return a
        except Exception:
            return dims

    def _is_missing(v) -> bool:
        if v is None:
            return True
        if isinstance(v, str) and v.strip() == "":
            return True
        return False

    def _to_float_safe(v):
        if _is_missing(v):
            return None
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v)
        try:
            from decimal import Decimal
            if isinstance(v, Decimal):
                return float(v)
        except Exception:
            pass
        if isinstance(v, str):
            s = v.strip().replace(",", ".")
            if s == "":
                return None
            try:
                return float(s)
            except Exception:
                return None
        return None

    for idx, row in enumerate(rows_in):
        try:
            marketplace_id = row.get("marketplace_id")
            market_code = mp_code_by_id.get(str(marketplace_id), None)
            if not market_code:
                _skip("unknown_marketplace_id")
                continue

            market_code = str(market_code).strip().upper()

            asin = row.get("asin")
            if _is_missing(asin):
                _skip("missing_asin")
                continue

            # --- our dims (cm + g) ---
            our_length_raw = row.get("our_length", row.get("Length"))
            our_width_raw = row.get("our_width", row.get("Width"))
            our_height_raw = row.get("our_height", row.get("Height"))
            our_weight_raw = row.get("our_weight", row.get("Weight"))

            if any(_is_missing(v) for v in (our_length_raw, our_width_raw, our_height_raw, our_weight_raw)):
                _skip("missing_our_dims")
                continue

            our_length_cm = _to_float_safe(our_length_raw)
            our_width_cm = _to_float_safe(our_width_raw)
            our_height_cm = _to_float_safe(our_height_raw)
            our_weight_g = _to_float_safe(our_weight_raw)

            if any(v is None for v in (our_length_cm, our_width_cm, our_height_cm, our_weight_g)):
                _skip("missing_our_dims")
                continue

            # --- amazon dims + units ---
            a_len = row.get("item_length")
            a_len_u = row.get("length_unit")
            a_wid = row.get("item_width")
            a_wid_u = row.get("width_unit")
            a_hgt = row.get("item_height")
            a_hgt_u = row.get("height_unit")
            a_wgt = row.get("item_weight")
            a_wgt_u = row.get("weight_unit")

            if any(_is_missing(v) for v in (a_len, a_len_u, a_wid, a_wid_u, a_hgt, a_hgt_u, a_wgt, a_wgt_u)):
                _skip("missing_amazon_dims")
                continue

            try:
                amazon_length_cm = to_cm(a_len, a_len_u)
                amazon_width_cm = to_cm(a_wid, a_wid_u)
                amazon_height_cm = to_cm(a_hgt, a_hgt_u)
                amazon_weight_g = to_g(a_wgt, a_wgt_u)
            except Exception:
                _skip("conversion_failed")
                continue

            # --- AMAZON fee comes from DB ---
            amazon_fba_raw = row.get("amazon_fba_fees")
            amazon_currency = (row.get("amazon_fee_currency") or "").strip().upper()
            amazon_fee_updated_at = row.get("amazon_fee_updated_at")
            amazon_fee_listing_price = row.get("amazon_fee_listing_price")

            amazon_fba = _to_float_safe(amazon_fba_raw)
            listing_price_with_vat = _to_float_safe(amazon_fee_listing_price)

            if amazon_fba is None:
                _skip("missing_db_fees")
                continue

            try:
                amazon_fee_f = float(amazon_fba)
            except Exception:
                _skip("db_fee_parse_failed")
                continue

            # --- OUR fee comes from standard or low-price card depending on listing price ---
            try:
                our_tier, our_bracket, our_fee, our_fee_program = fee_for_price_aware(
                    market=market_code,
                    length_cm=float(our_length_cm),
                    width_cm=float(our_width_cm),
                    height_cm=float(our_height_cm),
                    weight_g=float(our_weight_g),
                    price_with_vat=listing_price_with_vat,
                )
                our_fee_f = float(our_fee)
            except Exception:
                _skip("fee_lookup_failed")
                continue

            if amazon_fee_f <= our_fee_f:
                _skip("not_negative_impact")
                continue

            inventory_item_id = row.get("inventory_item_id")
            inventory_importtoys = row.get("importtoys")
            product_title = row.get("product_title")
            item_name = row.get("item_name")
            image = row.get("image")

            if isinstance(product_title, str) and product_title.strip():
                title = product_title.strip()
            elif isinstance(item_name, str) and item_name.strip():
                title = item_name.strip()
            else:
                title = ""

            image_out = image if isinstance(image, str) else ""
            if isinstance(image_out, str):
                image_out = image_out.strip()

            kept.append(
                {
                    "inventory_item_id": inventory_item_id,
                    "inventory_importtoys": inventory_importtoys,
                    "title": title,
                    "image": image_out,
                    "asin": asin,
                    "market": market_code,
                    "marketplace_id": marketplace_id,

                    "amazon_fee": amazon_fee_f,
                    "amazon_fee_source": "db",
                    "amazon_fee_currency": amazon_currency,
                    "amazon_fee_updated_at": amazon_fee_updated_at,
                    "amazon_fee_listing_price": listing_price_with_vat,

                    "our_fee": our_fee_f,
                    "our_fee_program": our_fee_program,
                    "delta_fee": float(amazon_fee_f - our_fee_f),

                    "amazon": {
                        "weight_g": float(amazon_weight_g),
                        "dims_cm": _sorted_dims_desc([amazon_length_cm, amazon_width_cm, amazon_height_cm]),
                    },
                    "our": {
                        "tier": our_tier,
                        "bracket": our_bracket,
                        "weight_g": float(our_weight_g),
                        "dims_cm": _sorted_dims_desc([our_length_cm, our_width_cm, our_height_cm]),
                        "price_with_vat": listing_price_with_vat,
                    },
                }
            )

        except Exception as e:
            skipped_errors += 1
            _skip("exception")
            if logged_row_errors < MAX_ROW_ERROR_LOGS:
                logger.exception(
                    "fee_audit unexpected exception row idx=%s asin=%r marketplace_id=%r reason=%s",
                    idx,
                    row.get("asin"),
                    row.get("marketplace_id"),
                    str(e),
                )
                logged_row_errors += 1
            continue

    if skipped_errors:
        logger.warning(
            "fee_audit summary: received_rows=%s kept_rows=%s skipped_errors=%s (logged %s exceptions, cap=%s)",
            len(rows_in),
            len(kept),
            skipped_errors,
            logged_row_errors,
            MAX_ROW_ERROR_LOGS,
        )

    return {
        "ok": True,
        "meta": {
            "received_rows": len(rows_in),
            "kept_rows": len(kept),
            "skipped_errors": skipped_errors,
            "skipped_reasons": skipped_reasons,
        },
        "rows": kept,
    }
