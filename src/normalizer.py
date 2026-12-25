"""Cleaned Persian/Arabic/English text & phone normalizer for Scoutify.

Fixes issues noted in matchify's audit:
- Removed noisy dataset-specific translations (`dobiro`, `andorra`, `leymer`, etc.).
- Added common Google Maps venue stop-words (`بیکری`, `نانوایی`, `شیرینی`, `بستنی`, `جلاتو`, `آبمیوه`, `bakery`, `roastery`, `bistro`).
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional

ARABIC_TO_PERSIAN = str.maketrans({
    "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "أ": "ا", "إ": "ا", "آ": "ا",
    "ؤ": "و", "ئ": "ی", "ٱ": "ا",
    "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
    "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
    "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
})

REMOVE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\u0640\u064b-\u065f\u0670]")
PUNCT_RE = re.compile(r"[^\w\s\u0600-\u06ff]+")
MULTISPACE_RE = re.compile(r"\s+")

STOP_WORDS = {
    # Persian venue generics
    "کافه", "کافی", "شاپ", "کافیشاپ", "رستوران", "کافهرستوران",
    "قنادی", "شیرینی", "نانوایی", "بیکری", "بستنی", "جلاتو", "ابمیوه", "آبمیوه",
    "شعبه", "مجموعه", "سرای", "باغ", "عمارت", "کتاب", "گالری", "فروشگاه", "تهران",
    # English venue generics
    "cafe", "coffee", "shop", "coffeeshop", "restaurant", "bistro", "lounge",
    "bakery", "patisserie", "pastry", "roastery", "roasters", "gelato", "ice",
    "cream", "juice", "bar", "house", "branch", "tehran", "the", "and",
}

DUP_CHARS_RE = re.compile(r"(.)\1+")
VOWELS_SPACE_RE = re.compile(r"[aeiou ]+")

# Order matters: match multi-character English digraphs before single letters.
# Maps both Persian and English onto a shared single-character phonetic alphabet
# so Levenshtein distance treats e.g. ش/sh, خ/kh, چ/ch, ژ/zh/j as 1 unit.
EN_DIGRAPH_SUBS = (
    (re.compile(r"tch"), "C"),
    (re.compile(r"ph"), "f"),
    (re.compile(r"kh"), "X"),
    (re.compile(r"sh"), "S"),
    (re.compile(r"ch"), "C"),
    (re.compile(r"zh"), "j"),
    (re.compile(r"gh"), "q"),
    (re.compile(r"qu"), "k"),
    (re.compile(r"oo|ou|uu"), "u"),
    (re.compile(r"ee|ea|ei|ey|ai"), "i"),
    (re.compile(r"c(?=[eiy])"), "s"),
    (re.compile(r"c"), "k"),
    (re.compile(r"x"), "ks"),
)

PHONETIC_MAP: Dict[str, str] = {
    "ا": "a", "ب": "b", "پ": "p", "ت": "t", "ث": "s", "ج": "j", "چ": "C",
    "ح": "h", "خ": "X", "د": "d", "ذ": "z", "ر": "r", "ز": "z", "ژ": "j",
    "س": "s", "ش": "S", "ص": "s", "ض": "z", "ط": "t", "ظ": "z", "ع": "a",
    "غ": "q", "ف": "f", "ق": "q", "ک": "k", "گ": "g", "ل": "l", "م": "m",
    "ن": "n", "و": "v", "ه": "h", "ی": "i",
    "w": "v", "y": "i",
}


def normalize_text(text: Optional[str], remove_stop_words: bool = True) -> str:
    if not text:
        return ""
    s = text.lower().translate(ARABIC_TO_PERSIAN)
    s = REMOVE_CHARS_RE.sub(" ", s)
    s = PUNCT_RE.sub(" ", s)
    s = MULTISPACE_RE.sub(" ", s).strip()
    if not remove_stop_words:
        return s
    tokens = [t for t in s.split() if t not in STOP_WORDS]
    return " ".join(tokens) if tokens else s


def to_phonetic(text: Optional[str]) -> str:
    norm = normalize_text(text, remove_stop_words=True)
    if not norm:
        return ""
    s = norm
    for pat, repl in EN_DIGRAPH_SUBS:
        s = pat.sub(repl, s)
    out: List[str] = []
    for ch in s:
        if ch in PHONETIC_MAP:
            out.append(PHONETIC_MAP[ch])
        elif ch.isalnum() or ch == " ":
            out.append(ch)
    res = MULTISPACE_RE.sub(" ", "".join(out)).strip()
    return DUP_CHARS_RE.sub(r"\1", res)


def to_consonant_skeleton(text_or_phon: Optional[str], *, is_phonetic: bool = False) -> str:
    """Strips vowels and spaces from a canonical phonetic string for Persian↔English matching."""
    if not text_or_phon:
        return ""
    phon = text_or_phon if is_phonetic else to_phonetic(text_or_phon)
    if not phon:
        return ""
    return DUP_CHARS_RE.sub(r"\1", VOWELS_SPACE_RE.sub("", phon))


def normalize_phone(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    digits = re.sub(r"\D+", "", raw.translate(ARABIC_TO_PERSIAN))
    if not digits:
        return None
    if digits.startswith("0098"):
        digits = digits[4:]
    elif digits.startswith("98") and len(digits) > 10:
        digits = digits[2:]
    if digits.startswith("0") and len(digits) >= 10:
        digits = digits[1:]
    return digits if len(digits) >= 7 else None
