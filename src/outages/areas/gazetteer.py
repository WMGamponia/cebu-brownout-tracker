"""Resolve barangay tokens to PSGC codes: exact within the listed towns, then alias, then
other VECO town, else unmatched (spec 4.1, 4.3). Pure: the only I/O is `load()` reading the
packaged CSVs. No fuzzy auto-match; `suggest()` only feeds the review queue.
"""

from __future__ import annotations

import csv
import difflib
import re
import unicodedata
from dataclasses import dataclass
from importlib import resources

from outages.areas.segment import Segmented
from outages.config import VECO_TOWNS

NOT_BARANGAY = "not_barangay"
_ABBREV = (
    (re.compile(r"\bsto\b\.?\s*"), "santo "),
    (re.compile(r"\bsta\b\.?\s*"), "santa "),
    (re.compile(r"\bpob\b\.?\s*"), "poblacion "),
)
# `Brgy. Binaliw`, `Brgys. Pitalo`, `Barangay Luz` (VECO's wording since Dec 2026). No barangay
# in the gazetteer starts with one of these words.
_PREFIX = re.compile(r"^(?:brgys?|barangays?)\b\.?\s*")


def normalize_name(s: str) -> str:
    """Matching key: NFKC, casefold, `-` = space, collapsed, no trailing `.`, Sto./Sta./Pob.,
    no leading `Brgy.`/`Barangay`.

    Roman numerals stay as written (`Lawaan I` != `Lawaan 1`)."""
    s = unicodedata.normalize("NFKC", s).casefold().replace("-", " ").strip()
    s = _PREFIX.sub("", s)
    for pat, repl in _ABBREV:
        s = pat.sub(repl, s)
    return " ".join(s.split()).rstrip(".").strip()


def _fold(key: str) -> str:
    """A normalized key without diacritics (`niño` -> `nino`); search only, never resolve."""
    return "".join(c for c in unicodedata.normalize("NFKD", key) if not unicodedata.combining(c))


@dataclass(frozen=True)
class BarangayMatch:
    name_raw: str
    town_psgc: str | None
    psgc_code: str | None
    match: str  # exact | alias | ambiguous | other_town | unmatched


@dataclass(frozen=True)
class _Brgy:
    code: str
    name: str
    town: str
    town_psgc: str


@dataclass(frozen=True)
class Place:
    """A barangay as shown to a subscriber (Phase 3)."""

    code: str
    name: str
    town: str
    town_psgc: str


class Gazetteer:
    def __init__(
        self,
        barangays: list[_Brgy],
        aliases: dict[tuple[str, str], str],
        display: dict[str, str] | None = None,
    ):
        self._by_code = {b.code: b for b in barangays}
        self._by_name: dict[str, list[_Brgy]] = {}
        for b in barangays:
            self._by_name.setdefault(normalize_name(b.name), []).append(b)
        self._aliases = aliases  # (town or "*", normalized alias) -> code or NOT_BARANGAY
        self._display = display or {}  # code -> name shown to people (never used to match)

    @classmethod
    def from_rows(
        cls, barangays: list[dict], aliases: list[dict], display: list[dict] | None = None
    ) -> Gazetteer:
        brgys = [_Brgy(r["psgc_code"], r["name"], r["town"], r["town_psgc"]) for r in barangays]
        al = {(r["town"], normalize_name(r["alias"])): r["target"] for r in aliases}
        names = {r["psgc_code"]: r["name"] for r in display or []}
        return cls(brgys, al, names)

    def _place(self, b: _Brgy) -> Place:
        return Place(b.code, self._display.get(b.code, b.name), b.town, b.town_psgc)

    def resolve(self, seg: Segmented) -> tuple[list[BarangayMatch], list[str]]:
        """Matches for every barangay token, in order, and the `not_barangay` names."""
        listed = [t for t in seg.towns if t in VECO_TOWNS]
        matches: list[BarangayMatch] = []
        not_brgy: list[str] = []
        for raw in seg.barangay_tokens:
            key = normalize_name(raw)
            cands = self._by_name.get(key, [])
            inside = [b for b in cands if b.town in listed]
            if inside:
                kind = "exact" if len(inside) == 1 else "ambiguous"
                matches += [BarangayMatch(raw, b.town_psgc, b.code, kind) for b in inside]
                continue
            target = next(
                (self._aliases[(t, key)] for t in [*listed, "*"] if (t, key) in self._aliases),
                None,
            )
            if target == NOT_BARANGAY:
                not_brgy.append(raw)
                continue
            if target is not None:
                b = self._by_code[target]
                matches.append(BarangayMatch(raw, b.town_psgc, b.code, "alias"))
                continue
            if cands:
                matches += [BarangayMatch(raw, b.town_psgc, b.code, "other_town") for b in cands]
                continue
            town = VECO_TOWNS[listed[0]] if len(listed) == 1 else None
            matches.append(BarangayMatch(raw, town, None, "unmatched"))
        return matches, not_brgy

    def place(self, code: str) -> Place | None:
        b = self._by_code.get(code)
        return self._place(b) if b else None

    def search(self, query: str) -> list[Place]:
        """Barangays a subscriber may mean by `query`: exact normalized names in any VECO town,
        plus alias targets (any town); deduped, sorted by town then name. No fuzzy matching."""
        key = _fold(normalize_name(query))  # a phone keyboard may type `Sto Nino`
        if not key:
            return []
        found = {b.code: b for name, bs in self._by_name.items() if _fold(name) == key for b in bs}
        for (_, alias), target in self._aliases.items():
            if _fold(alias) == key and target in self._by_code:
                found[target] = self._by_code[target]
        return sorted((self._place(b) for b in found.values()), key=lambda p: (p.town, p.name))

    def suggest(self, name: str, n: int = 3) -> list[str]:
        """Closest gazetteer names (`Name (Town)`), for the review queue only."""
        keys = difflib.get_close_matches(normalize_name(name), list(self._by_name), n, 0.6)
        return [f"{b.name} ({b.town})" for k in keys for b in self._by_name[k]][:n]


def _read(name: str) -> list[dict]:
    text = (resources.files("outages") / "areas" / name).read_text(encoding="utf-8")
    return list(csv.DictReader(text.splitlines()))


def load() -> Gazetteer:
    """The packaged `barangays.csv`, `aliases.csv` and `display_names.csv`."""
    return Gazetteer.from_rows(
        _read("barangays.csv"), _read("aliases.csv"), _read("display_names.csv")
    )
