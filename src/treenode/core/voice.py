"""Voice readout evaluation: run a filter query (with date templates),
clean/split hashtags for natural TTS, and format the first N words of each
matching node's name for speech synthesis."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from treenode.core.query import expand_date_templates, run_query
from treenode.core.store import Store

DEFAULT_MAX_WORDS = 10
_TERMINAL_PUNCT = frozenset(".!?;:")

# Matches treenode's tag parser (`core/tags.py`), keeping numeric `#123` intact.
_TAG_RE = re.compile(r"""(?<![^\s(\[{"'])(?<!\]\()(?<!\[\[)#([\w@/-]+)""")
_EMPTY_WRAPPERS_RE = re.compile(r"\(\s*\)|\[\s*\]")
_CAMEL_LOWER_UPPER_RE = re.compile(r"([a-z])([A-Z])")
_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_ALPHA_DIGIT_RE = re.compile(r"([A-Za-z])(\d)")
_DIGIT_ALPHA_RE = re.compile(r"(\d)([A-Za-z]{2,})")

# Unambiguous / guarded suffixes when stuck onto a lowercase word without a separator.
# Ordered longest-first so e.g. `blvd` matches before `bvd`, `crt` before `ct`.
_JOINED_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("blvd", "boulevard"),
    ("pkwy", "parkway"),
    ("cres", "crescent"),
    ("gdns", "gardens"),
    ("bvd", "boulevard"),
    ("crt", "court"),
    ("pde", "parade"),
    ("tce", "terrace"),
    ("hwy", "highway"),
    ("fwy", "freeway"),
    ("cct", "circuit"),
    ("grv", "grove"),
    ("jct", "junction"),
    ("trl", "trail"),
    ("esp", "esplanade"),
    ("hts", "heights"),
    ("ave", "avenue"),
    ("dr", "drive"),
    ("pl", "place"),
    ("ln", "lane"),
    ("sq", "square"),
    ("cl", "close"),
    ("cr", "crescent"),
    ("ct", "court"),
    ("st", "street"),
    ("rd", "road"),
)

_ST_EXCEPTIONS = frozenset({
    "against", "amongst", "whilst", "amidst", "angst", "earnst",
    "analyst", "catalyst",
})
_RD_EXCEPTIONS = frozenset({"byrd"})
_LN_EXCEPTIONS = frozenset({"kiln", "lincoln"})
_CRES_EXCEPTIONS = frozenset({"acres"})
_AVE_EXCEPTIONS = frozenset({
    "behave", "forgave", "engrave", "concave", "octave", "microwave",
    "heatwave", "shockwave", "shortwave", "soundwave", "aftershave",
    "misbehave", "autoclave", "conclave", "enclave",
})

# Standalone token expansions inside multi-word hashtags (after splitting separators/camelCase).
_TRAILING_TAG_ABBR: dict[str, str] = {
    "st": "street",
    "rd": "road",
    "crt": "court",
    "ct": "court",
    "ave": "avenue",
    "av": "avenue",
    "dr": "drive",
    "pl": "place",
    "ln": "lane",
    "bvd": "boulevard",
    "blvd": "boulevard",
    "pde": "parade",
    "tce": "terrace",
    "ter": "terrace",
    "cres": "crescent",
    "cr": "crescent",
    "cct": "circuit",
    "cl": "close",
    "hwy": "highway",
    "fwy": "freeway",
    "pkwy": "parkway",
    "esp": "esplanade",
    "grv": "grove",
    "gr": "grove",
    "sq": "square",
    "hts": "heights",
    "gdns": "gardens",
    "jct": "junction",
    "trl": "trail",
    "cir": "circle",
    "apt": "apartment",
    "bldg": "building",
    "dept": "department",
}

_LEADING_TAG_ABBR: dict[str, str] = {
    "st": "saint",
    "mt": "mount",
    "dr": "doctor",
    "pt": "point",
}

_GENERAL_TAG_ABBR: dict[str, str] = {
    "appt": "appointment",
    "appts": "appointments",
    "mgmt": "management",
    "govt": "government",
    "msg": "message",
    "msgs": "messages",
    "mtg": "meeting",
    "mtgs": "meetings",
    "pkg": "package",
    "acct": "account",
    "accts": "accounts",
    "inv": "invoice",
    "rx": "prescription",
    "wk": "week",
    "yr": "year",
    "yrly": "yearly",
    "mthly": "monthly",
    "wkly": "weekly",
}


def _split_joined_token(tok: str) -> list[str]:
    """Split a single alphanumeric tag piece on unambiguous joined prefixes/suffixes
    (e.g. `loyolacrt` -> `['loyola', 'court']`, `smithst` -> `['smith', 'street']`,
    `mtwaverley` -> `['mount', 'waverley']`) while avoiding false splits on normal words."""
    low = tok.lower()
    if len(low) < 5 or not low.isalpha():
        return [tok]

    # Leading `mt` + name (e.g. `mtwaverley` -> `mount waverley`)
    if low.startswith("mt") and len(low) >= 5:
        rest = tok[2:]
        return ["mount", *_split_joined_token(rest)]

    for suf, expanded in _JOINED_SUFFIXES:
        if not low.endswith(suf):
            continue
        stem_len = len(low) - len(suf)
        if stem_len < 3:
            continue
        prev = low[stem_len - 1]
        if suf == "st":
            if prev in "aeiour" or low in _ST_EXCEPTIONS:
                continue
        elif suf == "rd":
            if prev in "aeiour" or low in _RD_EXCEPTIONS:
                continue
        elif suf == "ave":
            if prev == "e" or low in _AVE_EXCEPTIONS:
                continue
        elif suf == "ct":
            if prev in "aeiounc":
                continue
        elif suf == "hts":
            if prev == "g":
                continue
        elif suf == "ln":
            if low in _LN_EXCEPTIONS:
                continue
        elif suf == "cres":
            if low in _CRES_EXCEPTIONS:
                continue
        return [tok[:stem_len], expanded]

    return [tok]


def clean_hashtag_for_speech(body: str) -> str:
    """Turn a hashtag body (without `#`) into natural spoken words.
    Strips `#`, splits `/`, `-`, `_`, `@`, camelCase, letter/digit boundaries,
    and expands common street/place/work abbreviations."""
    raw = body.rstrip("-/")
    # Split on structural separators first
    raw_parts = [p for p in re.split(r"[/_\-@]+", raw) if p]
    words: list[str] = []
    for part in raw_parts:
        # Split camelCase and letter-digit boundaries
        s = _CAMEL_ACRONYM_RE.sub(r"\1 \2", part)
        s = _CAMEL_LOWER_UPPER_RE.sub(r"\1 \2", s)
        s = _ALPHA_DIGIT_RE.sub(r"\1 \2", s)
        s = _DIGIT_ALPHA_RE.sub(r"\1 \2", s)
        for piece in s.split():
            words.extend(_split_joined_token(piece))

    if not words:
        return ""

    # Expand standalone abbreviations inside the tag
    out: list[str] = []
    n = len(words)
    for i, w in enumerate(words):
        wl = w.lower()
        if i == 0 and n > 1 and wl in _LEADING_TAG_ABBR:
            out.append(_LEADING_TAG_ABBR[wl])
        elif i == n - 1 and n > 1 and wl in _TRAILING_TAG_ABBR:
            out.append(_TRAILING_TAG_ABBR[wl])
        elif wl in _GENERAL_TAG_ABBR:
            out.append(_GENERAL_TAG_ABBR[wl])
        else:
            out.append(w)
    return " ".join(out)


def clean_node_name_for_speech(text: str, *, skip_tags: bool = False) -> str:
    """Prepare a node name for TTS: either strip real `#tags` (falling back to
    cleaned tags if the entire name is tags) or replace each `#tag` with its
    spoken form."""
    def _is_real_tag(body: str) -> bool:
        b = body.rstrip("-/")
        return bool(b) and any(c.isalpha() for c in b)

    if skip_tags:
        stripped = _TAG_RE.sub(lambda m: "" if _is_real_tag(m.group(1)) else m.group(0), text)
        stripped = _EMPTY_WRAPPERS_RE.sub("", stripped)
        if stripped.strip():
            return " ".join(stripped.split())

    cleaned = _TAG_RE.sub(
        lambda m: clean_hashtag_for_speech(m.group(1)) if _is_real_tag(m.group(1)) else m.group(0),
        text,
    )
    return " ".join(cleaned.split())


def take_first_words(text: str, max_words: int) -> str:
    """Return the first `max_words` whitespace-separated words of `text`
    (`max_words <= 0` returns all words normalized with single spaces)."""
    words = text.split()
    if max_words > 0:
        words = words[:max_words]
    return " ".join(words)


def format_voice_text(name: str, snippets: list[str]) -> str:
    """Join spoken item snippets into natural speech-ready text."""
    parts: list[str] = []
    for raw in snippets:
        s = raw.strip()
        if not s:
            continue
        if s[-1] not in _TERMINAL_PUNCT:
            s += "."
        parts.append(s)
    if not parts:
        clean_name = name.strip()
        return f"No items for {clean_name}." if clean_name else "No items."
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class VoiceItem:
    id: int
    name: str
    spoken: str


@dataclass(frozen=True, slots=True)
class VoiceReadoutResult:
    id: int
    name: str
    query: str
    expanded_query: str
    max_words: int
    skip_tags: bool
    items: tuple[VoiceItem, ...]
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "id": self.id,
            "name": self.name,
            "query": self.query,
            "expanded_query": self.expanded_query,
            "max_words": self.max_words,
            "skip_tags": self.skip_tags,
            "count": len(self.items),
            "items": [
                {"id": it.id, "name": it.name, "spoken": it.spoken}
                for it in self.items
            ],
            "text": self.text,
        }


def list_voice_readouts(store: Store) -> list[dict[str, Any]]:
    return store.read("SELECT * FROM voice_readout ORDER BY position, id")


def find_voice_readout(store: Store, name: str) -> dict[str, Any] | None:
    clean = name.strip()
    if not clean:
        return None
    return store.read_one(
        "SELECT * FROM voice_readout WHERE name = ? COLLATE NOCASE",
        (clean,),
    )


def evaluate_voice_readout(
    store: Store,
    readout: dict[str, Any],
    *,
    now: datetime | None = None,
) -> VoiceReadoutResult:
    """Evaluate a `voice_readout` row against `store` at `now`."""
    query = str(readout["query"])
    max_words = int(readout.get("max_words", DEFAULT_MAX_WORDS))
    skip_tags = bool(readout.get("skip_tags", 0))
    expanded = expand_date_templates(query, now)
    ids = run_query(store, query, now=now)
    idx = store.index
    items: list[VoiceItem] = []
    for nid in ids:
        if nid not in idx:
            continue
        node_name = idx.get(nid).name
        cleaned = clean_node_name_for_speech(node_name, skip_tags=skip_tags)
        spoken = take_first_words(cleaned, max_words)
        if spoken:
            items.append(VoiceItem(id=nid, name=node_name, spoken=spoken))
    text = format_voice_text(str(readout["name"]), [it.spoken for it in items])
    return VoiceReadoutResult(
        id=int(readout["id"]),
        name=str(readout["name"]),
        query=query,
        expanded_query=expanded,
        max_words=max_words,
        skip_tags=skip_tags,
        items=tuple(items),
        text=text,
    )
