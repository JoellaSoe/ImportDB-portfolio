"""Container spreadsheet values, pallets, and stored line representations."""

import logging
import re

import pandas as pd
from werkzeug.datastructures import FileStorage

from db import execute_insert, execute_query, fetch_all, fetch_one
from product_files import ALLOWED_EXCEL_MIME_TYPES


EXCEL_ALLOWED_EXTENSIONS = {"xlsx", "xls"}


_PALLET_TOKEN_RE = re.compile(
    r"""
    (?P<code>[A-Z])
    (?:
        \s*[-:=]?\s*(?P<num>\d{1,6})          # Q16, Q-16, Q:16, Q=16
      | \s*\(\s*(?P<num_paren>\d{1,6})\s*\)   # Q(16)
    )?
    """,
    re.VERBOSE,
)


def allowed_excel_file(filename: str) -> bool:
    return bool(filename) and "." in filename and filename.rsplit(".", 1)[1].lower() in EXCEL_ALLOWED_EXTENSIONS


def allowed_excel_upload(file: FileStorage) -> bool:
    return (
        bool(file and file.filename)
        and allowed_excel_file(file.filename)
        and (file.mimetype or "").lower() in ALLOWED_EXCEL_MIME_TYPES
    )


def _safe_int(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return int(float(v))
    except Exception:
        return None


def _safe_float(v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return float(v)
    except Exception:
        return None


def _safe_str(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip()
    return s if s else None


def parse_pallet_cartons(value):
    if value is None:
        return []
    s = str(value).strip().upper()
    if not s:
        return []

    s = s.replace(",", " ").replace(";", " ").replace("/", " ").replace("\\", " ")

    found = []
    for m in _PALLET_TOKEN_RE.finditer(s):
        code = m.group("code")
        num = m.group("num") or m.group("num_paren")
        cartons = int(num) if num is not None else None
        logging.info(f"Pallet letter found: {code}, Cartons: {cartons}")
        found.append((code, cartons))

    out = {}
    order = []
    for code, cartons in found:
        if code not in out:
            out[code] = cartons
            order.append(code)
        else:
            if out[code] is not None and cartons is not None:
                out[code] += cartons
            elif out[code] is None and cartons is not None:
                out[code] = cartons

    return [(c, out[c]) for c in order]


def get_or_create_pallet_id(upload_id_local, pallet_code):
    pallet_id = execute_insert(
        """
        INSERT INTO container_pallets (upload_id, pallet_code)
        VALUES (%s, %s)
        ON DUPLICATE KEY UPDATE pallet_id = LAST_INSERT_ID(pallet_id)
        """,
        (upload_id_local, pallet_code),
    )
    return int(pallet_id)


def insert_line_pallets(cur, line_id_local, upload_id_local, pallets_cell):
    parsed = parse_pallet_cartons(pallets_cell)
    if not parsed:
        return

    for pallet_code, cartons in parsed:
        cur.execute(
            """
            INSERT INTO container_pallets (upload_id, pallet_code)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE pallet_id = LAST_INSERT_ID(pallet_id)
            """,
            (upload_id_local, pallet_code),
        )
        pid = cur.lastrowid
        cur.execute(
            """
            INSERT INTO container_upload_line_pallets (line_id, pallet_id, cartons)
            VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE cartons = VALUES(cartons)
            """,
            (line_id_local, pid, cartons),
        )


def container_mixed_box_pallet_summary(mix_box):
    pallet = _safe_str((mix_box or {}).get("palletletter")) or ""
    cartons = _safe_int((mix_box or {}).get("cartons")) or 0
    return f"{pallet}({cartons})" if pallet and cartons > 0 else pallet


def normalize_mixed_box_palletletter(value):
    raw = _safe_str(value)
    if not raw:
        return ""

    parsed = parse_pallet_cartons(raw)
    if len(parsed) != 1:
        raise ValueError("Use exactly one pallet letter for a mixed box")
    return parsed[0][0]


def backfill_printed_container_carton_snapshots(upload_id):
    """Freeze a usable carton quantity for legacy printed rows that have none."""
    missing = fetch_all(
        """
        SELECT
          l.line_id,
          l.items,
          l.cartons,
          p.usa_carton,
          COALESCE(SUM(ulp.cartons), 0) AS assigned_cartons
        FROM container_upload_lines l
        LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
        LEFT JOIN container_upload_line_pallets ulp ON ulp.line_id = l.line_id
        WHERE l.upload_id = %s
          AND COALESCE(l.printed, 0) = 1
          AND l.in_carton IS NULL
        GROUP BY l.line_id, l.items, l.cartons, p.usa_carton
        """,
        (upload_id,),
    ) or []

    for row in missing:
        items = _safe_int(row.get("items"))
        cartons = _safe_int(row.get("cartons"))
        if not cartons or cartons < 1:
            cartons = _safe_int(row.get("assigned_cartons"))

        recovered = None
        if items and items > 0 and cartons and cartons > 0 and items % cartons == 0:
            recovered = items // cartons
        if not recovered or recovered < 1:
            recovered = _safe_int(row.get("usa_carton"))
        if not recovered or recovered < 1:
            continue

        execute_query(
            """
            UPDATE container_upload_lines
            SET in_carton = %s
            WHERE line_id = %s AND in_carton IS NULL AND COALESCE(printed, 0) = 1
            """,
            (recovered, row.get("line_id")),
        )


def get_container_upload_lines_with_mixes(upload_id):
    # Older printed rows could still be linked to ProductInfo. Repair each one
    # once before reading it, preferably from its historical items/cartons.
    backfill_printed_container_carton_snapshots(upload_id)
    lines = fetch_all("""
        SELECT
          l.*,
          p.ProductTitle,
          p.Country   AS country,
          COALESCE(NULLIF(TRIM(p.Modelnumber), ''), l.productcode) AS productcode,
          p.Weight    AS weight,
          CASE
            WHEN COALESCE(l.printed, 0) = 1
              OR COALESCE(l.in_carton_override, 0) = 1
              THEN COALESCE(l.in_carton, p.usa_carton)
            ELSE p.usa_carton
          END AS in_carton,
          COALESCE(l.in_carton_override, 0) AS in_carton_override,
          l.in_carton AS row_in_carton,
          p.usa_carton AS product_in_carton,
          COALESCE(p.inventory_multiplier, 1) AS inventory_multiplier,
          COALESCE(
            GROUP_CONCAT(
              CONCAT(cp.pallet_code, '(', COALESCE(ulp.cartons, ''), ')')
              ORDER BY cp.pallet_code SEPARATOR ' '
            ),
            ''
          ) AS pallet_summary
        FROM container_upload_lines l
        LEFT JOIN ProductInfo p ON p.idProductInfo = l.idProductInfo
        LEFT JOIN container_upload_line_pallets ulp ON ulp.line_id = l.line_id
        LEFT JOIN container_pallets cp ON cp.pallet_id = ulp.pallet_id
        WHERE l.upload_id = %s
        GROUP BY l.line_id
        ORDER BY l.line_id ASC
    """, (upload_id,)) or []

    mixed_boxes = fetch_all("""
        SELECT mixed_box_id, upload_id, mix_sku, palletletter, cartons,
               COALESCE(printed, 0) AS printed, created_by, created_at, updated_at
        FROM container_mixed_boxes
        WHERE upload_id = %s
        ORDER BY mixed_box_id ASC
    """, (upload_id,)) or []

    children_by_mix = {}
    standalone = []
    for line in lines:
        mid = line.get("mixed_box_id")
        if mid:
            children_by_mix.setdefault(int(mid), []).append(line)
        else:
            line["row_type"] = "normal"
            line["row_key"] = f"line-{line.get('line_id')}"
            line["parent_cartons"] = 1
            standalone.append(line)

    blocks = []
    emitted_lines = set()

    for mix in mixed_boxes:
        mid = int(mix["mixed_box_id"])
        children = sorted(
            children_by_mix.get(mid, []),
            key=lambda r: (
                _safe_int(r.get("mixed_child_sort")) if _safe_int(r.get("mixed_child_sort")) is not None else 999999,
                _safe_int(r.get("line_id")) or 0,
            )
        )
        cartons = _safe_int(mix.get("cartons")) or 0

        items_per_box = 0
        unit_total_per_box = 0.0
        weight_g_per_box = 0.0
        for child in children:
            qty = _safe_int(child.get("items")) or 0
            items_per_box += qty

            unit_price = _safe_float(child.get("unitprice_eur"))
            child_total = _safe_float(child.get("total_price"))
            if child_total is None and unit_price is not None:
                child_total = qty * unit_price
            unit_total_per_box += child_total or 0.0

            weight_g = _safe_float(child.get("weight")) or 0.0
            weight_g_per_box += qty * weight_g

        parent = {
            "row_type": "mix_parent",
            "row_key": f"mix-{mid}",
            "line_id": None,
            "mixed_box_id": mid,
            "ProductTitle": "Mix",
            "productcode": "",
            "ASIN": "",
            "SKU": mix.get("mix_sku") or "",
            "FNSKU": "",
            "LABELS": "",
            "items": items_per_box * cartons,
            "items_per_box": items_per_box,
            "unitprice_eur": round(unit_total_per_box, 2),
            "total_price": round(unit_total_per_box * cartons, 2),
            "pallets": mix.get("palletletter") or "",
            "palletletter": mix.get("palletletter") or "",
            "pallet_summary": container_mixed_box_pallet_summary(mix),
            "cartons": cartons,
            "in_carton": None,
            "row_in_carton": None,
            "product_in_carton": None,
            "in_carton_override": 0,
            "weight": round(weight_g_per_box, 2),
            "total_weight": round((weight_g_per_box * cartons) / 1000.0, 2),
            "country": "",
            "hs_code": "",
            "version_id": "",
            "printed": int(mix.get("printed") or 0),
            "created_by": mix.get("created_by"),
            "created_at": mix.get("created_at"),
            "updated_at": mix.get("updated_at"),
            "child_count": len(children),
        }
        block_rows = [parent]

        for idx, child in enumerate(children, start=1):
            emitted_lines.add(int(child["line_id"]))
            child["row_type"] = "mix_child"
            child["row_key"] = f"mix-{mid}-line-{child.get('line_id')}"
            child["parent_mixed_box_id"] = mid
            child["parent_mix_sku"] = mix.get("mix_sku") or ""
            child["parent_cartons"] = cartons
            child["parent_palletletter"] = mix.get("palletletter") or ""
            child["mixed_child_sort"] = _safe_int(child.get("mixed_child_sort")) or idx
            # For mixed children, quantity is per mixed box. Carton math is parent-owned.
            child["cartons"] = None
            child["in_carton"] = child.get("items")
            child["pallet_summary"] = ""
            block_rows.append(child)

        sort_key = min([_safe_int(c.get("line_id")) or 999999999 for c in children], default=999999999)
        blocks.append((sort_key, block_rows))

    for line in standalone:
        if int(line.get("line_id")) not in emitted_lines:
            blocks.append((_safe_int(line.get("line_id")) or 999999999, [line]))

    rows = []
    for _sort_key, block_rows in sorted(blocks, key=lambda x: x[0]):
        rows.extend(block_rows)
    return rows


def get_cheapest_purchase_unit_price(id_product_info):
    if not id_product_info:
        return None
    row = fetch_one("""
        SELECT price_per_unit
        FROM PurchaseDetails
        WHERE idProductInfo = %s
          AND price_per_unit IS NOT NULL
          AND price_per_unit > 0
        ORDER BY price_per_unit ASC, purchase_detail_id DESC
        LIMIT 1
    """, (id_product_info,))
    return _safe_float(row.get("price_per_unit")) if row else None
