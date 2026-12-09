"""Audit two Amazon ASINs for swapped listing copy across marketplaces."""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output" / "amazon"
SOURCE_MARKETPLACE_CODE = "US"

MARKETPLACES = (
    {"id": "ATVPDKIKX0DER", "country": "United States", "code": "US", "region": "NA"},
    {"id": "A1PA6795UKMFR9", "country": "Germany", "code": "DE", "region": "EU"},
    {"id": "A1RKKUPIHCS9HS", "country": "Spain", "code": "ES", "region": "EU"},
    {"id": "APJ6JRA9NG5V4", "country": "Italy", "code": "IT", "region": "EU"},
    {"id": "A13V1IB3VIYZZH", "country": "France", "code": "FR", "region": "EU"},
    {"id": "A2NODRKZP88ZB9", "country": "Sweden", "code": "SE", "region": "EU"},
    {"id": "A28R8C7NBKEWEA", "country": "Ireland", "code": "IE", "region": "EU"},
    {"id": "A1805IZSGTT6HS", "country": "Netherlands", "code": "NL", "region": "EU"},
    {"id": "AMEN7PMS3EDWL", "country": "Belgium", "code": "BE", "region": "EU"},
    {"id": "A1F83G8C2ARO7P", "country": "United Kingdom", "code": "UK", "region": "EU"},
    {"id": "A1C3SOZRARQ6R3", "country": "Poland", "code": "PL", "region": "EU"},
)
MARKETPLACE_BY_CODE = {row["code"]: row for row in MARKETPLACES}

CONTENT_ATTRIBUTES = {
    "title": "item_name",
    "bullet_points": "bullet_point",
    "description": "product_description",
}
GENERIC_WORDS = {
    "about",
    "amazon",
    "and",
    "avec",
    "das",
    "der",
    "des",
    "die",
    "for",
    "from",
    "con",
    "les",
    "mit",
    "pack",
    "pour",
    "set",
    "the",
    "und",
    "with",
}


@dataclass
class ListingCopy:
    asin: str
    marketplace_id: str
    title: str = ""
    bullet_points: list[str] | None = None
    description: str = ""
    found: bool = False
    error: str = ""

    def __post_init__(self):
        if self.bullet_points is None:
            self.bullet_points = []

    @property
    def combined(self) -> str:
        return "\n".join(
            value
            for value in [self.title, *self.bullet_points, self.description]
            if value
        )


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _values_for_marketplace(
    attributes: dict[str, Any],
    attribute_name: str,
    marketplace_id: str,
) -> list[str]:
    rows = attributes.get(attribute_name) or []
    matching = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("marketplace_id") == marketplace_id
    ]
    values = []
    for row in matching:
        value = _clean_text(row.get("value"))
        if value and value not in values:
            values.append(value)
    return values


def extract_listing_copy(payload: dict[str, Any], asin: str, marketplace_id: str) -> ListingCopy:
    attributes = payload.get("attributes") or {}
    title_values = _values_for_marketplace(attributes, "item_name", marketplace_id)
    bullet_points = _values_for_marketplace(attributes, "bullet_point", marketplace_id)
    descriptions = _values_for_marketplace(attributes, "product_description", marketplace_id)

    if not title_values:
        for summary in payload.get("summaries") or []:
            if summary.get("marketplaceId") == marketplace_id:
                title = _clean_text(summary.get("itemName"))
                if title:
                    title_values.append(title)
                    break

    found = bool(title_values or bullet_points or descriptions)
    return ListingCopy(
        asin=asin,
        marketplace_id=marketplace_id,
        title=title_values[0] if title_values else "",
        bullet_points=bullet_points,
        description="\n".join(descriptions),
        found=found,
    )


def _normalized_text(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _tokens(value: str) -> set[str]:
    return {
        token
        for token in _normalized_text(value).split()
        if len(token) >= 3 and token not in GENERIC_WORDS
    }


def _text_similarity(candidate: str, expected: str) -> float:
    left = _normalized_text(candidate)
    right = _normalized_text(expected)
    if not left or not right:
        return 0.0
    sequence = SequenceMatcher(None, left, right).ratio()
    left_tokens = set(left.split())
    right_tokens = set(right.split())
    expected_coverage = len(left_tokens & right_tokens) / max(1, len(right_tokens))
    return 0.55 * sequence + 0.45 * expected_coverage


def content_similarity(candidate: ListingCopy, expected: ListingCopy) -> float:
    title_score = _text_similarity(candidate.title, expected.title)
    body_score = _text_similarity(
        "\n".join([*candidate.bullet_points, candidate.description]),
        "\n".join([*expected.bullet_points, expected.description]),
    )
    return round(0.72 * title_score + 0.28 * body_score, 4)


def _anchor_coverage(candidate: ListingCopy, expected: ListingCopy, other: ListingCopy) -> float:
    expected_unique = _tokens(expected.title) - _tokens(other.title)
    if not expected_unique:
        return 0.0
    candidate_tokens = _tokens(candidate.combined)
    return len(candidate_tokens & expected_unique) / len(expected_unique)


def classify_copy(
    candidate: ListingCopy,
    expected: ListingCopy,
    other: ListingCopy,
) -> dict[str, Any]:
    if not candidate.found:
        return {
            "verdict": "not_found",
            "expected_score": 0.0,
            "other_score": 0.0,
            "expected_anchor_coverage": 0.0,
            "other_anchor_coverage": 0.0,
            "reason": candidate.error or "No title, bullet points, or description returned.",
        }

    expected_score = content_similarity(candidate, expected)
    other_score = content_similarity(candidate, other)
    expected_anchor = round(_anchor_coverage(candidate, expected, other), 4)
    other_anchor = round(_anchor_coverage(candidate, other, expected), 4)

    expected_total = 0.75 * expected_score + 0.25 * expected_anchor
    other_total = 0.75 * other_score + 0.25 * other_anchor
    difference = other_total - expected_total

    if other_total >= 0.42 and difference >= 0.14 and other_anchor > expected_anchor:
        verdict = "likely_swapped"
        reason = "Copy is materially closer to the other ASIN's US content."
    elif expected_total >= 0.34 and expected_total - other_total >= 0.08:
        verdict = "likely_correct"
        reason = "Copy is closer to this ASIN's US content."
    else:
        verdict = "review"
        reason = "Automated comparison is not decisive; inspect the included copy."

    return {
        "verdict": verdict,
        "expected_score": expected_score,
        "other_score": other_score,
        "expected_anchor_coverage": expected_anchor,
        "other_anchor_coverage": other_anchor,
        "reason": reason,
    }


def _load_credentials():
    load_dotenv(REPO_ROOT / ".env")
    load_dotenv(Path(__file__).resolve().parent / ".env")


def fetch_catalog_payloads(
    asins: list[str],
    marketplaces: list[dict[str, str]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    _load_credentials()
    from amazon_api import AmazonAPI

    clients = {
        "EU": AmazonAPI(region="eu", timeout=45),
        "NA": AmazonAPI(region="na", timeout=45),
    }
    payloads: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}

    for marketplace in marketplaces:
        client = clients[marketplace["region"]]
        for asin in asins:
            key = f"{marketplace['id']}:{asin}"
            try:
                payloads[key] = client.get(
                    f"catalog/2022-04-01/items/{asin}",
                    params={
                        "marketplaceIds": marketplace["id"],
                        "includedData": "attributes,summaries",
                    },
                )
            except Exception as exc:
                errors[key] = str(exc)
            time.sleep(1.05)
    return payloads, errors


def build_report(
    asins: list[str],
    marketplaces: list[dict[str, str]],
    payloads: dict[str, dict[str, Any]],
    errors: dict[str, str],
) -> dict[str, Any]:
    copies: dict[tuple[str, str], ListingCopy] = {}
    for marketplace in marketplaces:
        for asin in asins:
            key = f"{marketplace['id']}:{asin}"
            if key in payloads:
                copy = extract_listing_copy(payloads[key], asin, marketplace["id"])
            else:
                copy = ListingCopy(
                    asin=asin,
                    marketplace_id=marketplace["id"],
                    error=errors.get(key, "Catalog response was unavailable."),
                )
            copies[(marketplace["code"], asin)] = copy

    source_copies = {asin: copies[(SOURCE_MARKETPLACE_CODE, asin)] for asin in asins}
    if not all(copy.found for copy in source_copies.values()):
        raise RuntimeError("Both ASINs must exist in the US marketplace to establish reference copy.")

    results = []
    for marketplace in marketplaces:
        code = marketplace["code"]
        asin_results = []
        for index, asin in enumerate(asins):
            other_asin = asins[1 - index]
            copy = copies[(code, asin)]
            assessment = classify_copy(copy, source_copies[asin], source_copies[other_asin])
            asin_results.append({
                "asin": asin,
                **assessment,
                "copy": asdict(copy),
            })

        verdicts = [row["verdict"] for row in asin_results]
        if verdicts == ["likely_swapped", "likely_swapped"]:
            marketplace_verdict = "pair_likely_swapped"
        elif "likely_swapped" in verdicts:
            marketplace_verdict = "possible_one_sided_swap"
        elif verdicts == ["likely_correct", "likely_correct"]:
            marketplace_verdict = "pair_likely_correct"
        elif "not_found" in verdicts:
            marketplace_verdict = "incomplete"
        else:
            marketplace_verdict = "review"

        results.append({
            "marketplace": marketplace,
            "verdict": marketplace_verdict,
            "items": asin_results,
        })

    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_marketplace": SOURCE_MARKETPLACE_CODE,
        "asins": asins,
        "marketplaces": results,
        "fetch_errors": errors,
    }


def _selected_marketplaces(value: str) -> list[dict[str, str]]:
    codes = [code.strip().upper() for code in value.split(",") if code.strip()]
    unknown = [code for code in codes if code not in MARKETPLACE_BY_CODE]
    if unknown:
        raise ValueError(f"Unknown marketplace code(s): {', '.join(unknown)}")
    if SOURCE_MARKETPLACE_CODE not in codes:
        codes.insert(0, SOURCE_MARKETPLACE_CODE)
    return [MARKETPLACE_BY_CODE[code] for code in codes]


def _print_summary(report: dict[str, Any]) -> None:
    for marketplace in report["marketplaces"]:
        code = marketplace["marketplace"]["code"]
        print(f"\n{code}: {marketplace['verdict']}")
        for item in marketplace["items"]:
            title = item["copy"]["title"] or "(no title returned)"
            print(
                f"  {item['asin']} {item['verdict']} "
                f"own={item['expected_score']:.3f} other={item['other_score']:.3f}"
            )
            print(f"    {title}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check two ASINs for swapped titles, bullets, and descriptions."
    )
    parser.add_argument("asin_a")
    parser.add_argument("asin_b")
    parser.add_argument(
        "--marketplaces",
        default=",".join(row["code"] for row in MARKETPLACES),
        help="Comma-separated marketplace codes.",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    asins = [args.asin_a.strip().upper(), args.asin_b.strip().upper()]
    if len(set(asins)) != 2 or any(not re.fullmatch(r"[A-Z0-9]{10}", asin) for asin in asins):
        parser.error("Provide two different 10-character ASINs.")

    try:
        marketplaces = _selected_marketplaces(args.marketplaces)
        payloads, errors = fetch_catalog_payloads(asins, marketplaces)
        report = build_report(asins, marketplaces, payloads, errors)
    except Exception as exc:
        logging.exception("Listing content swap audit failed")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    output = args.output
    if output is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output = DEFAULT_OUTPUT_DIR / f"listing-content-swap-check-{stamp}.json"
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    _print_summary(report)
    print(f"\nFull report: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
