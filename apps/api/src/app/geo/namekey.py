"""How a name is compared. Standard library only, so any module can import it at its top."""

import re
import unicodedata


# Every mark people and keyboards write for an apostrophe.
_APOSTROPHE = re.compile("['’‘ʼ＇`´′]")


def name_key(text) -> str:
    """A name as compared: case, accents and punctuation ignored, a hyphen the same as
    a space — 'Térraba-Sierpe', 'terraba sierpe' and 'TERRABA SIERPE.' are one key.
    An apostrophe is dropped, not a space: "Cox's" and 'Coxs' are one key."""
    t = _APOSTROPHE.sub("", str(text if text is not None else ""))
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", t).split())
