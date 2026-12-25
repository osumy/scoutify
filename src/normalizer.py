"""Cleaned Persian/Arabic/English text & phone normalizer for Scoutify.

Fixes issues noted in matchify's audit and live Tehran validation:
- Removed noisy dataset-specific translations (`dobiro`, `andorra`, `leymer`, etc.).
- Keeps distinctive venue nouns (e.g. `کتاب`, `باغ`, `گالری`, `تهران`, `بیکری`,
  `شیرینی`, `بستنی`, `جلاتو`, `آبمیوه`) instead of stripping them as stop words,
  preventing unrelated venues like `کافه باغ` and `کافه کتاب` from collapsing to
  a shared generic token (`کافه`).
- Adds cross-script phonetic helpers handling medial/trailing Persian `و` vs
  English `oo`/`ou`/`o`/`u` and silent trailing `ه` vs `-e`/`-eh`.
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
POSSESSIVE_RE = re.compile(r"['’]s\b")
PUNCT_RE = re.compile(r"[^\w\s\u0600-\u06ff]+")
MULTISPACE_RE = re.compile(r"\s+")
PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06ff]")
LATIN_CHAR_RE = re.compile(r"[a-zA-Z]")

# Only pure generic venue qualifiers belong here. Distinctive nouns like
# کتاب (book), باغ (garden), گالری (gallery), تهران (Tehran), بیکری (bakery),
# بستنی (ice cream), etc. MUST stay so they differentiate venues properly.
STOP_WORDS = {
    # Persian pure generics
    "کافه", "کافی", "شاپ", "کافیشاپ", "رستوران", "کافهرستوران",
    "شعبه", "مجموعه",
    # English pure generics
    "cafe", "coffee", "shop", "coffeeshop", "restaurant", "bistro", "lounge",
    "bar", "branch", "the", "and",
}

DUP_CHARS_RE = re.compile(r"(.)\1+")
VOWELS_SPACE_RE = re.compile(r"[aeiou ]+")
CROSS_VOWELS_SPACE_RE = re.compile(r"[aei ]+")
EN_O_U_RE = re.compile(r"oo|ou|uu|ow|[ou]")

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


def has_persian(text: Optional[str]) -> bool:
    return bool(text and PERSIAN_CHAR_RE.search(text))


def has_latin(text: Optional[str]) -> bool:
    return bool(text and LATIN_CHAR_RE.search(text))


def is_cross_script(text_a: Optional[str], text_b: Optional[str]) -> bool:
    """True when one name contains Persian script and the other is primarily Latin."""
    a_fa, a_en = has_persian(text_a), has_latin(text_a)
    b_fa, b_en = has_persian(text_b), has_latin(text_b)
    return (a_fa and not b_fa and b_en) or (b_fa and not a_fa and a_en)


def normalize_text(text: Optional[str], remove_stop_words: bool = True) -> str:
    if not text:
        return ""
    s = text.lower().translate(ARABIC_TO_PERSIAN)
    s = REMOVE_CHARS_RE.sub(" ", s)
    s = POSSESSIVE_RE.sub("", s)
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


def to_cross_script_phonetic(norm_text: str, phon: str) -> str:
    """Maps a phonetic string onto a Persian↔English bridged form.

    - Bridges English `oo`/`ou`/`u`/`o`/`ow` to `v` so medial & trailing Persian
      `و` matches (`چوب`/`Choob`, `نون`/`Noon`, `لوتوس`/`Lotus`, `گردو`/`Gerdoo`).
    - Drops silent trailing Persian `ه` (`h`) and English trailing `-e`/`-eh`
      (`لاله`/`Lale`/`Laleh`, `خانه`/`Khane`/`Khaneh`, `پسته`/`Peste`).
    """
    if not phon:
        return ""
    is_fa = has_persian(norm_text)
    s = phon
    if is_fa:
        tokens = []
        for tok in s.split():
            if len(tok) >= 3 and tok.endswith("h"):
                tok = tok[:-1]
            tokens.append(tok)
        s = " ".join(tokens)
    else:
        s = EN_O_U_RE.sub("v", s)
        tokens = []
        for tok in s.split():
            if len(tok) >= 4 and tok.endswith("eh"):
                tok = tok[:-2]
            elif len(tok) >= 3 and tok.endswith("e"):
                tok = tok[:-1]
            tokens.append(tok)
        s = " ".join(tokens)
    return DUP_CHARS_RE.sub(r"\1", s)


def to_consonant_skeleton(
    text_or_phon: Optional[str],
    *,
    is_phonetic: bool = False,
    keep_v: bool = False,
) -> str:
    """Strips vowels and spaces from a canonical phonetic string for Persian↔English matching.

    When `keep_v=True`, retains `v` (used with `to_cross_script_phonetic` so Persian `و`
    aligns with English `oo`/`ou`/`u`/`o` without collapsing distinct vowels).
    """
    if not text_or_phon:
        return ""
    phon = text_or_phon if is_phonetic else to_phonetic(text_or_phon)
    if not phon:
        return ""
    pat = CROSS_VOWELS_SPACE_RE if keep_v else VOWELS_SPACE_RE
    return DUP_CHARS_RE.sub(r"\1", pat.sub("", phon))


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
