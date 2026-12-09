"""Display Amazon EU/UK shipment name dates in the user's local timezone."""

from datetime import datetime
import re
from zoneinfo import ZoneInfo


_NAME_DATE = re.compile(r"\((\d{2}/\d{2}/\d{4} \d{2}:\d{2}(?::\d{2})?)\)")


def amsterdam_shipment_name(name):
    """Convert parenthesized UK timestamps without changing the stored name."""
    if not name:
        return name

    def convert(match):
        value = match.group(1)
        date_format = "%d/%m/%Y %H:%M:%S" if len(value) == 19 else "%d/%m/%Y %H:%M"
        try:
            uk_date = datetime.strptime(value, date_format).replace(tzinfo=ZoneInfo("Europe/London"))
            local_date = uk_date.astimezone(ZoneInfo("Europe/Amsterdam"))
            return f"({local_date.strftime(date_format)})"
        except ValueError:
            return match.group(0)

    return _NAME_DATE.sub(convert, name)
