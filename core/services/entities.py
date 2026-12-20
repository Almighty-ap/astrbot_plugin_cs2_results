"""High-precision team/player entity matching for HLTV RSS news.

Designed to prevent false-positive ``@`` mention spam in group chats:
- Applies ``NEWS_AMBIGUOUS_TOKENS`` to ALL single tokens including official display
  names when matching case-insensitively: ambiguous official names require exact
  case-sensitive matching (ALL-CAPS for ``BIG``/``SAW``/``OG``/``RUSH``, distinctive
  mixed case for ``paiN``/``huNter-``/``FalleN``/``apEX``/``electroNic``, TitleCase
  with sentence-start guard for ``Heroic``/``Spirit``/``Wildcard``/``Legacy``/
  ``Imperial``, or explicit CS quote/interview/roster context for lowercase English
  player nicks like ``rain``/``frozen``/``device``/``fame``/``exit``/``drop``).
- Excludes noisy 2-3 char short team aliases (``gl``, ``ts``, ``ra``, ``bb``) and
  restricts cleaner 2-3 char short team aliases (``vp``, ``tl``, ``ef``, ``pv``,
  ``3d``, ``col``, ``ast``, ``c9``, ``nip``, ``lvg``, ``bcg``) to standalone
  ALL-UPPERCASE tokens only.
- Never blindly injects ``deleet(display)`` into the index (stopping ``s1n`` ->
  ``sin``, ``f0rest`` -> ``forest``, ``s1ren`` -> ``siren``, ``s1mple`` -> ``simple``).
- Blocks academy/sub-team false positives (``Spirit Academy``, ``NAVI Junior``,
  ``G2 Ares``, ``MOUZ NXT``, ``Vitality Bee``, etc.) via negative lookahead while
  still allowing explicit subscriptions to those sub-teams via longest-phrase match.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from core.services import aliases

_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'._-]*")

_OPEN_QUOTES = frozenset({'"', "'", "“", "‘"})
_CLOSE_QUOTES = frozenset({'"', "'", "”", "’"})
_CURRENCY_PREFIXES = frozenset({"$", "€", "£", "¥"})

# Sub-team / academy suffixes that must NOT match the parent organization.
SUBTEAM_SUFFIXES: frozenset[str] = frozenset(
    {
        "academy",
        "junior",
        "jr",
        "nxt",
        "ares",
        "bee",
        "fe",
        "female",
        "rising",
        "talent",
        "youngsters",
        "impact",
        "equipa",
        "prodigy",
    }
)

# Negative-lookahead matcher checked right after a candidate team phrase span.
# Note: no leading '^' so ``.match(text, pos)`` anchors at ``pos`` without slicing.
_SUBTEAM_LOOKAHEAD_RE = re.compile(
    r"\s+(?:academy|junior|jr\.?|nxt|ares|bee|fe|female|rising|talent|youngsters|impact|equipa|prodigy)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

# High-noise 2-3 char team aliases blocked even in ALL-UPPERCASE RSS text.
BLOCKED_SHORT_TEAM_ALIASES: frozenset[str] = frozenset({"gl", "ts", "ra", "bb"})

# Ambiguous English words / leet collisions / slang tokens denied from case-insensitive
# matching (applied to ALL tokens INCLUDING official display names).
NEWS_AMBIGUOUS_TOKENS: frozenset[str] = frozenset(
    {
        # Legacy slang / short tokens / numeric memes
        "a",
        "b",
        "p",
        "x",
        "s1",
        "k3",
        "2k",
        "3k",
        "4k",
        "5k",
        "ee",
        "mo",
        "pm",
        "pm2.5",
        "pdf",
        "pee",
        "259",
        "911",
        "su3",
        "bot",
        "ex3",
        # Deleeted / alias English collisions
        "simple",
        "bit",
        "sin",
        "forest",
        "siren",
        "gio",
        "wonderful",
        "exercise",
        "exercice",
        "major",
        # Ambiguous official team names
        "big",
        "saw",
        "og",
        "pain",
        "heroic",
        "spirit",
        "wildcard",
        "legacy",
        "imperial",
        "liquid",
        "complexity",
        "sharks",
        # Ambiguous official player nicknames
        "exit",
        "drop",
        "try",
        "story",
        "history",
        "fame",
        "rain",
        "frozen",
        "device",
        "ultimate",
        "grim",
        "fear",
        "happy",
        "rush",
        "junior",
        "somebody",
        "attacker",
        "hunter",
        "fallen",
        "apex",
        "electronic",
        "lucky",
        "snow",
        "icy",
        "summer",
        "mercury",
        "blitz",
        "techno",
        "starry",
    }
)
_NEWS_AMBIGUOUS_TOKENS = NEWS_AMBIGUOUS_TOKENS

# Official teams commonly styled in TitleCase (even if HLTV official casing is ALL-CAPS
# like HEROIC) that require TitleCase/ALL-CAPS + sentence-start disambiguation.
_TITLECASE_AMBIGUOUS_TEAMS: frozenset[str] = frozenset(
    {
        "heroic",
        "spirit",
        "wildcard",
        "legacy",
        "imperial",
        "liquid",
        "complexity",
        "sharks",
    }
)

# Multi-word team aliases that are also common lowercase English phrases.
_CAPITALIZED_MULTIWORD_PHRASES: frozenset[tuple[str, ...]] = frozenset(
    {
        ("team", "spirit"),
        ("team", "liquid"),
    }
)

# Tokens immediately following a sentence-start TitleCase ambiguous team name
# that confirm it refers to the esports organization rather than ordinary English.
_CS_TEAM_FOLLOW_WORDS: frozenset[str] = frozenset(
    {
        "acquire",
        "acquired",
        "acquires",
        "add",
        "added",
        "adds",
        "advance",
        "advanced",
        "advances",
        "announce",
        "announced",
        "announces",
        "awper",
        "beat",
        "beats",
        "bench",
        "benched",
        "benches",
        "book",
        "booked",
        "books",
        "bow",
        "bowed",
        "bows",
        "claim",
        "claimed",
        "claims",
        "coach",
        "complete",
        "completed",
        "completes",
        "confirm",
        "confirmed",
        "confirms",
        "core",
        "crash",
        "crashed",
        "crashes",
        "crush",
        "crushed",
        "crushes",
        "defeat",
        "defeated",
        "defeats",
        "dominate",
        "dominated",
        "dominates",
        "down",
        "downed",
        "downs",
        "drop",
        "dropped",
        "drops",
        "duo",
        "edge",
        "edged",
        "edges",
        "eliminate",
        "eliminated",
        "eliminates",
        "enter",
        "entered",
        "enters",
        "exit",
        "exited",
        "exits",
        "extend",
        "extended",
        "extends",
        "face",
        "faced",
        "faces",
        "fall",
        "falls",
        "fell",
        "field",
        "fielded",
        "fields",
        "headline",
        "headlined",
        "headlines",
        "igl",
        "lineup",
        "loan",
        "loaned",
        "loans",
        "lock",
        "locked",
        "locks",
        "lose",
        "loses",
        "lost",
        "meet",
        "meets",
        "met",
        "outlast",
        "outlasted",
        "outlasts",
        "part",
        "parted",
        "parts",
        "play",
        "played",
        "plays",
        "promote",
        "promoted",
        "promotes",
        "qualify",
        "qualified",
        "qualifies",
        "reach",
        "reached",
        "reaches",
        "recruit",
        "recruited",
        "recruits",
        "release",
        "released",
        "releases",
        "replace",
        "replaced",
        "replaces",
        "reveal",
        "revealed",
        "reveals",
        "rifler",
        "roster",
        "secure",
        "secured",
        "secures",
        "sign",
        "signed",
        "signs",
        "squad",
        "star",
        "survive",
        "survived",
        "survives",
        "sweep",
        "sweeps",
        "swept",
        "top",
        "topped",
        "tops",
        "trio",
        "unveil",
        "unveiled",
        "unveils",
        "upset",
        "upsets",
        "v",
        "vs",
        "win",
        "wins",
        "withdraw",
        "withdraws",
        "withdrew",
        "won",
    }
)

# Explicit CS player role / roster-move tokens directly preceding an ambiguous
# lowercase player nick (e.g. "Astralis bench device", "AWPer device", "rifler frozen").
_CS_PLAYER_PREV_WORDS: frozenset[str] = frozenset(
    {
        "awper",
        "bench",
        "benched",
        "benches",
        "igl",
        "loan",
        "loaned",
        "loans",
        "lurker",
        "mvp",
        "promote",
        "promoted",
        "promotes",
        "re-sign",
        "re-signed",
        "re-signs",
        "recruit",
        "recruited",
        "recruits",
        "release",
        "released",
        "releases",
        "replace",
        "replaced",
        "replaces",
        "rifler",
        "rookie",
        "sign",
        "signed",
        "signs",
        "stand-in",
        "veteran",
    }
)

# Determiners/modifiers that turn "sign" into a noun ("no sign", "a sign", "warning signs").
_SIGN_NOUN_GUARDS: frozenset[str] = frozenset(
    {"a", "any", "first", "good", "no", "positive", "the", "warning"}
)

# Explicit player-career verbs directly following an ambiguous lowercase player nick.
_CS_PLAYER_NEXT_WORDS: frozenset[str] = frozenset(
    {
        "joined",
        "joins",
        "leaves",
        "left",
        "re-signed",
        "re-signs",
        "retired",
        "retires",
    }
)

_CS_PLAYER_NEXT_BIGRAMS: frozenset[tuple[str, str]] = frozenset(
    {
        ("claims", "mvp"),
        ("claimed", "mvp"),
        ("earns", "mvp"),
        ("earned", "mvp"),
        ("named", "mvp"),
        ("returns", "to"),
        ("returned", "to"),
        ("stepped", "down"),
        ("steps", "down"),
        ("wins", "mvp"),
        ("won", "mvp"),
    }
)

_INTERVIEW_COLON_RE = re.compile(r':\s*["“\']')
_RATING_PAREN_RE = re.compile(r"\s*\(\s*[0-2]\.\d\d\b")

MatchMode = Literal["ci", "upper", "exact", "title_or_ctx", "strict_ctx", "cap_phrase"]


class TargetLike(Protocol):
    kind: str
    target_key: str
    display: str


@dataclass(frozen=True, slots=True)
class _Token:
    norm: str
    raw: str
    start: int
    end: int
    raw_end: int
    is_possessive: bool
    is_quoted: bool
    at_sentence_start: bool


@dataclass(frozen=True, slots=True)
class MatchRule:
    target_key: str
    mode: MatchMode
    exact_forms: frozenset[str] = frozenset()


def _normalize_token(raw_token: str) -> str:
    tok = (raw_token or "").casefold().strip("._'-")
    if tok.endswith("'s") and len(tok) > 3:
        tok = tok[:-2].rstrip("._'-")
    return tok


def _tokens(text: str) -> tuple[str, ...]:
    normalized_text = (text or "").replace("’", "'").replace("‘", "'")
    out: list[str] = []
    for raw in _TOKEN_RE.findall(normalized_text):
        tok = _normalize_token(raw)
        if tok:
            out.append(tok)
    return tuple(out)


def _is_sentence_start(text: str, start: int) -> bool:
    prefix = text[:start].rstrip()
    if not prefix:
        return True
    # Peel leading open quote(s)/paren(s) right before the token.
    while prefix and prefix[-1] in _OPEN_QUOTES | {"(", "["}:
        prefix = prefix[:-1].rstrip()
    if not prefix:
        return True
    last = prefix[-1]
    if last in ".!?:;\n|—–":
        return True
    # Headline separator dash surrounded by whitespace ("Breaking - Heroic ...")
    if last == "-" and (len(prefix) == 1 or prefix[-2].isspace()):
        return True
    return False


def _tokenize(text: str) -> tuple[str, list[_Token]]:
    norm_text = (text or "").replace("’", "'").replace("‘", "'")
    tokens: list[_Token] = []
    for match in _TOKEN_RE.finditer(norm_text):
        raw = match.group(0)
        start = match.start()
        end = match.end()

        # Trim trailing sentence periods / underscores (never strip internal dots like Virtus.pro).
        while raw and raw[-1] in "._":
            raw = raw[:-1]
            end -= 1
        if not raw:
            continue

        raw_end = end
        is_quoted = False
        is_possessive = False

        # Detect single-quote wrapper ('rain') where trailing ' was consumed by _TOKEN_RE.
        if (
            start > 0
            and norm_text[start - 1] == "'"
            and raw.endswith("'")
            and not raw.casefold().endswith("'s")
        ):
            raw = raw[:-1]
            end -= 1
            raw_end = end
            is_quoted = True

        # Strip possessive 's or trailing s' (e.g. "FaZe's", "Astralis'") while keeping raw_end
        # past the possessive so sub-team lookahead still sees "Spirit's Academy".
        if raw.casefold().endswith("'s") and len(raw) > 3:
            raw = raw[:-2]
            end -= 2
            is_possessive = True
        elif raw.endswith("'") and len(raw) > 2 and raw[-2].casefold() == "s":
            raw = raw[:-1]
            end -= 1
            is_possessive = True

        raw = raw.rstrip("._'")
        if not raw:
            continue
        end = start + len(raw)

        # Detect double/curly quote wrapper ("rain", “rain”).
        if (
            not is_quoted
            and start > 0
            and raw_end < len(norm_text)
            and norm_text[start - 1] in _OPEN_QUOTES
            and norm_text[raw_end] in _CLOSE_QUOTES
        ):
            is_quoted = True

        norm = raw.casefold().strip("._'-")
        if not norm:
            continue

        tokens.append(
            _Token(
                norm=norm,
                raw=raw,
                start=start,
                end=end,
                raw_end=raw_end,
                is_possessive=is_possessive,
                is_quoted=is_quoted,
                at_sentence_start=_is_sentence_start(norm_text, start),
            )
        )
    return norm_text, tokens


def _has_internal_uppercase(raw: str) -> bool:
    return any(ch.isupper() for ch in raw[1:]) and not raw.isupper()


def _classify_variant(
    variant: str,
    official_display: str,
    *,
    kind: str,
) -> tuple[tuple[str, ...], MatchMode, frozenset[str]] | None:
    """Validate an ASCII variant and determine its matching strictness mode."""
    raw = (variant or "").strip()
    if not raw or not raw.isascii():
        return None
    key = _tokens(raw)
    if not key:
        return None

    # Multi-word phrases are almost always unambiguous, except idioms like "team spirit".
    if len(key) > 1:
        if key in _CAPITALIZED_MULTIWORD_PHRASES:
            return key, "cap_phrase", frozenset()
        return key, "ci", frozenset()

    tok = key[0]
    if len(tok) < 2:
        return None

    official_raw = (official_display or "").strip()
    official_tokens = _tokens(official_raw)
    is_official = len(official_tokens) == 1 and tok == official_tokens[0]

    # Short 2-3 char team aliases (e.g. vp, gl, ts, ra, bb, tl, ef, pv, col, ast, 3d).
    if kind == "team" and not is_official and len(tok) <= 3:
        if tok in BLOCKED_SHORT_TEAM_ALIASES or tok in NEWS_AMBIGUOUS_TOKENS:
            return None
        return key, "upper", frozenset({tok.upper()})

    if not is_official:
        if tok in NEWS_AMBIGUOUS_TOKENS:
            return None
        if len(tok) == 2 and tok.isalpha():
            return None
        return key, "ci", frozenset()

    # Official single-token display name.
    needs_guard = tok in NEWS_AMBIGUOUS_TOKENS or (len(tok) == 2 and tok.isalpha())
    if not needs_guard:
        return key, "ci", frozenset()

    if kind == "team" and tok in _TITLECASE_AMBIGUOUS_TEAMS:
        return key, "title_or_ctx", frozenset()

    if _has_internal_uppercase(official_raw) or official_raw.endswith("-"):
        forms = {official_raw}
        stripped = official_raw.rstrip("-")
        if stripped:
            forms.add(stripped)
        return key, "exact", frozenset(forms)

    if official_raw.isupper():
        return key, "upper", frozenset({official_raw})

    if official_raw[:1].isupper() and official_raw[1:].islower():
        return key, "title_or_ctx", frozenset()

    return key, "strict_ctx", frozenset({official_raw})


def _matches_player_strict_context(
    norm_text: str,
    tokens: list[_Token],
    idx: int,
    rule: MatchRule,
) -> bool:
    tok = tokens[idx]
    # Must match the official lowercase form (blocks "Hall of Fame", "NAVI Junior", "Frozen out").
    if rule.exact_forms and tok.raw not in rule.exact_forms:
        return False

    # 1. Quoted nickname: Håvard "rain" Nygaard, Nicolai "device" Reedtz.
    if tok.is_quoted:
        return True

    # 2. HLTV interview headline format: rain: "We are ready"
    if tok.at_sentence_start and _INTERVIEW_COLON_RE.match(norm_text, tok.raw_end):
        return True

    # 3. HLTV rating parenthetical: rain (1.34)
    if _RATING_PAREN_RE.match(norm_text, tok.raw_end):
        return True

    # 4. Immediate CS role / roster-move word before the nickname.
    if idx > 0 and not tok.at_sentence_start:
        prev_tok = tokens[idx - 1]
        if prev_tok.norm in _CS_PLAYER_PREV_WORDS:
            if prev_tok.norm in {"sign", "signs", "signed"} and idx >= 2:
                if tokens[idx - 2].norm in _SIGN_NOUN_GUARDS:
                    return False
            return True

    # 5. Immediate unambiguous career verb after the nickname.
    if idx + 1 < len(tokens):
        next_tok = tokens[idx + 1]
        if not next_tok.at_sentence_start:
            if next_tok.norm in _CS_PLAYER_NEXT_WORDS:
                return True
            if idx + 2 < len(tokens):
                next2 = tokens[idx + 2]
                if not next2.at_sentence_start and (next_tok.norm, next2.norm) in _CS_PLAYER_NEXT_BIGRAMS:
                    return True

    return False


def _rule_matches_span(
    rule: MatchRule,
    norm_text: str,
    tokens: list[_Token],
    start_idx: int,
    size: int,
) -> bool:
    span = tokens[start_idx : start_idx + size]
    first = span[0]

    if rule.mode == "ci":
        # Guard pure-numeric player nicks (e.g. "910") against currency amounts like "$910".
        if size == 1 and first.raw.isdigit() and first.start > 0:
            if norm_text[first.start - 1] in _CURRENCY_PREFIXES:
                return False
        return True

    if rule.mode == "cap_phrase":
        return any(tok.raw[:1].isupper() for tok in span)

    if rule.mode == "upper":
        return first.raw.isupper()

    if rule.mode == "exact":
        return first.raw in rule.exact_forms

    if rule.mode == "title_or_ctx":
        raw = first.raw
        if raw.isupper() and len(raw) >= 3:
            return True
        if raw[:1].isupper() and raw[1:].islower():
            if not first.at_sentence_start:
                return True
            if first.is_possessive or first.is_quoted:
                return True
            next_idx = start_idx + size
            if next_idx < len(tokens):
                next_tok = tokens[next_idx]
                if not next_tok.at_sentence_start and next_tok.norm in _CS_TEAM_FOLLOW_WORDS:
                    return True
            return False
        # Lowercase occurrence of a TitleCase ambiguous name (e.g. "heroic effort", "a grim outlook")
        return first.is_quoted

    if rule.mode == "strict_ctx":
        return _matches_player_strict_context(norm_text, tokens, start_idx, rule)

    return False


def _extract_target_fields(target: Any) -> tuple[str, str, str]:
    if isinstance(target, Mapping):
        kind = str(target.get("kind") or "").strip()
        target_key = str(target.get("target_key") or "").strip()
        display = str(target.get("display") or "").strip()
        return kind, target_key, display
    kind = str(getattr(target, "kind", "") or "").strip()
    target_key = str(getattr(target, "target_key", "") or "").strip()
    display = str(getattr(target, "display", "") or "").strip()
    return kind, target_key, display


def _add_rule(
    index: dict[tuple[str, ...], list[MatchRule]],
    key: tuple[str, ...],
    rule: MatchRule,
) -> None:
    bucket = index.setdefault(key, [])
    if rule not in bucket:
        bucket.append(rule)


@dataclass
class NewsEntityMatcher:
    team_index: dict[tuple[str, ...], list[MatchRule]] = field(default_factory=dict)
    player_index: dict[tuple[str, ...], list[MatchRule]] = field(default_factory=dict)

    @classmethod
    def from_targets(
        cls,
        targets: Iterable[TargetLike | Mapping[str, Any] | object],
    ) -> NewsEntityMatcher:
        """Build an entity matcher from subscribed target objects or dicts."""
        matcher = cls()
        for target in targets:
            kind, target_key, display = _extract_target_fields(target)
            if not target_key or not display:
                continue

            if kind == "team":
                variants: set[str] = {display}
                variants.update(aliases.team_alias_variants(display))
                for variant in list(variants):
                    if any(sep in variant for sep in (".", "-", "_")):
                        variants.add(re.sub(r"[._-]+", " ", variant))
                for variant in variants:
                    classified = _classify_variant(variant, display, kind="team")
                    if classified is not None:
                        key, mode, exact_forms = classified
                        _add_rule(
                            matcher.team_index,
                            key,
                            MatchRule(target_key=target_key, mode=mode, exact_forms=exact_forms),
                        )
            elif kind == "player":
                # Do NOT blindly inject deleet(display): stops s1n->sin, f0rest->forest, etc.
                variants = {display}
                variants.update(aliases.player_alias_variants(display))
                for variant in variants:
                    classified = _classify_variant(variant, display, kind="player")
                    if classified is not None:
                        key, mode, exact_forms = classified
                        _add_rule(
                            matcher.player_index,
                            key,
                            MatchRule(target_key=target_key, mode=mode, exact_forms=exact_forms),
                        )
        return matcher

    def match(self, text: str) -> tuple[set[str], set[str]]:
        """Return ``(matched_team_keys, matched_player_keys)`` for an RSS text."""
        norm_text, tokens = _tokenize(text)
        if not tokens:
            return set(), set()

        max_len = max(
            [len(key) for key in self.team_index]
            + [len(key) for key in self.player_index]
            + [1]
        )
        teams: set[str] = set()
        players: set[str] = set()

        i = 0
        while i < len(tokens):
            matched_len = 0
            for size in range(min(max_len, len(tokens) - i), 0, -1):
                phrase = tuple(tok.norm for tok in tokens[i : i + size])
                team_rules = self.team_index.get(phrase)
                player_rules = self.player_index.get(phrase)
                if not team_rules and not player_rules:
                    continue

                last_tok = tokens[i + size - 1]
                has_subteam_suffix = bool(
                    team_rules and _SUBTEAM_LOOKAHEAD_RE.match(norm_text, last_tok.raw_end)
                )

                matched_team_keys: set[str] = set()
                if team_rules:
                    for rule in team_rules:
                        if _rule_matches_span(rule, norm_text, tokens, i, size):
                            matched_team_keys.add(rule.target_key)

                # Block parent team match when followed by a sub-team suffix (e.g.
                # "Spirit Academy", "NAVI Junior", "G2 Ares", "MOUZ NXT", "Vitality Bee").
                # Also guard sentence-start TitleCase names like "Spirit Academy win" where
                # the parent team wouldn't match sentence-start alone, by consuming the compound.
                is_subteam_compound = has_subteam_suffix and (
                    bool(matched_team_keys)
                    or tokens[i].raw[:1].isupper()
                )
                if is_subteam_compound:
                    matched_len = size + 1
                    break

                hit_players: set[str] = set()
                if player_rules:
                    for rule in player_rules:
                        if _rule_matches_span(rule, norm_text, tokens, i, size):
                            hit_players.add(rule.target_key)

                if matched_team_keys or hit_players:
                    teams.update(matched_team_keys)
                    players.update(hit_players)
                    matched_len = size
                    break

            i += matched_len or 1

        return teams, players


__all__ = [
    "BLOCKED_SHORT_TEAM_ALIASES",
    "NEWS_AMBIGUOUS_TOKENS",
    "SUBTEAM_SUFFIXES",
    "MatchMode",
    "MatchRule",
    "NewsEntityMatcher",
    "TargetLike",
]
