"""Name normalization shared by every source that identifies players or teams
by name rather than NHL id."""
from __future__ import annotations

import re
import unicodedata

# Players whom Yahoo (or another source) names differently from the NHL, the bot's
# registry: normalized name shown -> the NHL's, normalized. Every matcher compares
# normalized names, so one entry here makes both spellings the same player.
NAME_ALIASES = {
    "william borgen": "will borgen",  # Yahoo "William Borgen", NHL "Will Borgen" (Nico, 2026-12-11)
    "jacob middleton": "jake middleton",  # Yahoo's website and chat (Transactions, 2026-11-19)
    "thomas novak": "tommy novak",  # the same (Transactions, 2026-10-07)
}
_ALIAS_IN_TEXT = re.compile(r"(?<![a-z])(" + "|".join(map(re.escape, NAME_ALIASES)) + r")(?![a-z])")


# OCR can drop the space after an initial's dot: "l.Nabokov" (Transactions, 2026-12-20),
# "T.J.Hughes" (the league chat, 2026-12-28), which then read as one word and named no
# one. A dot running into a word gets its space back; "T.J." itself stays together.
_DOT_RUN_ON = re.compile(r"\.(?=[A-Za-z]{2})")


def _ascii_lower(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    ascii_text = _DOT_RUN_ON.sub(". ", ascii_text)
    return re.sub(r"[^a-z ]", "", ascii_text.lower().replace("-", " "))


def normalize_name(name: str) -> str:
    """'Tim Stützle' -> 'tim stutzle', "K'Andre Miller" -> 'kandre miller',
    'St. Louis Blues' -> 'st louis blues', 'William Borgen' -> 'will borgen'."""
    norm = _ascii_lower(name).strip()
    return NAME_ALIASES.get(norm, norm)


def normalize_text(text: str) -> str:
    """A line or message normalized as a name is, with every aliased name in it
    turned into the NHL's: 'BN William Borgen BOS - D' -> 'bn will borgen bos  d'."""
    return _ALIAS_IN_TEXT.sub(lambda m: NAME_ALIASES[m.group(1)], _ascii_lower(text).strip())
