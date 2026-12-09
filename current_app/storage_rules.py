# storage_rules.py
import re
from db import fetch_all, fetch_one, execute_query

R_STELLING = re.compile(r'^(\d+)_([A-Za-z]+)_(\d+)$')

def _parse(stelling_naam: str):
    m = R_STELLING.match(stelling_naam)
    if not m:
        raise ValueError(f"Bad StellingNaam: {stelling_naam}")
    row_num = int(m.group(1))
    col_letter = m.group(2)
    n = int(m.group(3))
    prefix = f"{row_num}_{col_letter}_"
    return row_num, col_letter, n, prefix

def _numbers_for_prefix(prefix: str):
    rows = fetch_all(
        "SELECT StellingId, StellingNaam FROM stellingen WHERE StellingNaam LIKE %s",
        (prefix + '%',)
    )
    nums = {}
    for r in rows:
        try:
            n = int(r['StellingNaam'].split('_')[-1])
            nums[n] = r['StellingId']
        except:
            continue
    if not nums:
        raise ValueError(f"No stellingen for prefix {prefix}")
    return nums  # {n: StellingId}

def _detect_layout(max_n: int):
    # Your rule: only max_n == 16 means 4-wide (4 columns x 4 layers).
    if max_n == 16:
        return (4, 4)
    # Otherwise it's 3-wide; layers = max_n / 3 must be an integer.
    if max_n % 3 == 0:
        return (3, max_n // 3)
    raise ValueError(f"Unsupported rack max index {max_n}; expected 16 or a multiple of 3.")


def _layer_base(n: int, layers: int) -> int:
    # 1..layers
    return ((n - 1) % layers) + 1

def _reserved_number_for_layer(base: int, columns: int, layers: int) -> int:
    if columns == 3:
        # middle column -> base + layers
        return base + layers
    if columns == 4:
        # right-most column -> base + 3*layers
        return base + 3 * layers
    raise ValueError("Unsupported column count")

def reserved_stelling_id_for(stelling_naam: str) -> int:
    """
    From any slot in a rack layer, compute the 'to-be-reserved' slot's StellingId.
    """
    _row, _col, n, prefix = _parse(stelling_naam)
    nums = _numbers_for_prefix(prefix)
    max_n = max(nums.keys())
    columns, layers = _detect_layout(max_n)
    base = _layer_base(n, layers)
    reserved_n = _reserved_number_for_layer(base, columns, layers)
    if reserved_n not in nums:
        raise ValueError(f"Reserved number {reserved_n} not found for prefix {prefix}")
    return nums[reserved_n]

def is_reserved(stelling_id: int) -> bool:
    row = fetch_one(
        "SELECT reserve_count FROM stelling_reservations WHERE reserved_stelling_id = %s",
        (stelling_id,)
    )
    return bool(row and row['reserve_count'] > 0)

def inc_reservation_for_reserved_id(reserved_stelling_id: int):
    execute_query(
        """
        INSERT INTO stelling_reservations (reserved_stelling_id, reserve_count)
        VALUES (%s, 1)
        ON DUPLICATE KEY UPDATE reserve_count = reserve_count + 1
        """,
        (reserved_stelling_id,)
    )

def dec_reservation_for_reserved_id(reserved_stelling_id: int):
    execute_query(
        "UPDATE stelling_reservations SET reserve_count = GREATEST(reserve_count - 1, 0) WHERE reserved_stelling_id = %s",
        (reserved_stelling_id,)
    )
    execute_query(
        "DELETE FROM stelling_reservations WHERE reserved_stelling_id = %s AND reserve_count <= 0",
        (reserved_stelling_id,)
    )
