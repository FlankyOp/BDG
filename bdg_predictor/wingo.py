"""Single source of truth for WinGo number -> colour/size mapping.

Canonical colour semantics: every number has one *primary* colour
(``NUMBER_COLOR_MAP`` / :func:`get_color`), and 0 and 5 are dual-colour
in the real game -- 0 is Red+Violet and 5 is Green+Violet
(``NUMBER_COLORS`` / :func:`get_colors`).  So 5 counts as Green (and
Violet), 0 counts as Red (and Violet), and Violet is its own colour
family hitting exactly {0, 5}.  Use :func:`color_matches` to test a
predicted colour against an actual number so dual-colour draws score
for either colour.

The dashboard's inline ``COLOR_MAP`` in ``dashboard.html`` must match
``NUMBER_COLOR_MAP`` here; ``tests/test_wingo.py`` enforces that.
"""

NUMBER_COLOR_MAP = {
    0: "Red",
    1: "Green",
    2: "Red",
    3: "Green",
    4: "Red",
    5: "Green",
    6: "Red",
    7: "Green",
    8: "Red",
    9: "Green",
}

# Full colour set per number: primary first, Violet second for 0 and 5.
NUMBER_COLORS = {
    number: ((primary, "Violet") if number in (0, 5) else (primary,))
    for number, primary in NUMBER_COLOR_MAP.items()
}

GAME_CODES = ("WinGo_30S", "WinGo_1M", "WinGo_3M", "WinGo_5M")


def validate_number(number):
    """Return ``number`` as an int in 0..9 or raise ValueError.

    Bools and floats are rejected outright (``True`` is not 1 and
    ``3.9``/``3.0`` must not silently truncate to 3); integer strings
    such as ``"7"`` from upstream JSON are accepted.
    """
    if isinstance(number, bool) or isinstance(number, float):
        raise ValueError("WinGo number must be an integer 0-9")
    try:
        value = int(number)
    except (TypeError, ValueError):
        raise ValueError("WinGo number must be an integer 0-9") from None
    if str(number).strip() not in {str(value)} and not isinstance(number, int):
        # Reject strings like "3.5"/"07" that int() would mangle.
        raise ValueError("WinGo number must be an integer 0-9")
    if not 0 <= value <= 9:
        raise ValueError("WinGo number must be an integer 0-9")
    return value


def get_color(number):
    """Primary colour for ``number`` (5 -> Green, 0 -> Red)."""
    return NUMBER_COLOR_MAP[validate_number(number)]


def get_colors(number):
    """All colours for ``number`` as a tuple, primary first.

    0 -> ("Red", "Violet"), 5 -> ("Green", "Violet"), others are
    single-element tuples of the primary colour.
    """
    return NUMBER_COLORS[validate_number(number)]


def color_matches(predicted, actual_number):
    """True if predicted colour ``predicted`` hits ``actual_number``.

    Violet matches 0 and 5; Red matches 0 but not 5; Green matches 5
    but not 0.  Unknown/non-string predictions never match.  An
    invalid ``actual_number`` raises ValueError via validate_number.
    """
    if not isinstance(predicted, str):
        return False
    return predicted.strip().title() in get_colors(actual_number)


def get_size(number):
    return "Small" if validate_number(number) < 5 else "Big"


def is_valid_game_code(game_code):
    return game_code in GAME_CODES


def next_period_id(period):
    """Date-aware next WinGo period ID, or None if unparseable.

    Format is YYYYMMDD + 5-digit game code + 4-digit daily sequence;
    sequence 9999 rolls to the next date at 0001, not sequence 10000.
    Other numeric IDs increment by one; a trailing numeric suffix is
    incremented preserving its width.
    """
    import re
    from datetime import date, timedelta

    if period is None:
        return None
    period_str = str(period).strip()
    if not period_str:
        return None
    match = re.fullmatch(r"(\d{8})(\d{5})(\d{4})", period_str)
    if match:
        date_part, game_part, seq_part = match.groups()
        seq = int(seq_part) + 1
        if seq <= 9999:
            return f"{date_part}{game_part}{seq:04d}"
        try:
            day = date(int(date_part[:4]), int(date_part[4:6]),
                       int(date_part[6:8])) + timedelta(days=1)
        except ValueError:
            return str(int(period_str) + 1)
        return f"{day:%Y%m%d}{game_part}0001"
    if period_str.isascii() and period_str.isdigit():
        return str(int(period_str) + 1)
    match = re.search(r"(\d+)$", period_str)
    if not match:
        return None
    suffix = match.group(1)
    return f"{period_str[:-len(suffix)]}{str(int(suffix) + 1).zfill(len(suffix))}"
