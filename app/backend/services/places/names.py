"""Place names: the one normalisation every search, match and unique check goes through.

The codifier writes the apostrophe as U+2019 in hundreds of names and trails spaces; people type U+0027, U+02BC or a
backtick. normalise_place_name makes them equal. It never transliterates: a Latin name does not match Cyrillic data.
"""
import re
import unicodedata

APOSTROPHES = "\u2019\u02bc'`\u2018"
_APOSTROPHE_TABLE = {ord(char): "'" for char in APOSTROPHES}
_SPACES = re.compile(r"\s+")


def normalise_place_name(name: str) -> str:
    """NFC, lower case, every apostrophe form to U+0027, whitespace collapsed, stripped"""
    text = unicodedata.normalize("NFC", name).translate(_APOSTROPHE_TABLE).lower()
    return _SPACES.sub(" ", text).strip()


def clean_place_name(name: str) -> str:
    """The name as stored: NFC, whitespace collapsed and stripped; the letters and the apostrophe the source wrote stay"""
    return _SPACES.sub(" ", unicodedata.normalize("NFC", name)).strip()
