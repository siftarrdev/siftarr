"""Parse season and episode information from release titles."""

import functools
import re
from dataclasses import dataclass
from datetime import date


@dataclass
class ParsedReleaseCoverage:
    season_numbers: tuple[int, ...]
    episode_number: int | None
    is_complete_series: bool = False

    @property
    def season_number(self) -> int | None:
        """Return the first covered season for legacy callers."""
        if not self.season_numbers:
            return None
        return self.season_numbers[0]


def serialize_release_coverage(coverage: ParsedReleaseCoverage) -> str | None:
    """Serialize multi-season coverage for storage on release records."""
    if coverage.episode_number is not None:
        return None
    if coverage.is_complete_series:
        return "*"
    if len(coverage.season_numbers) <= 1:
        return None
    return ",".join(str(season) for season in coverage.season_numbers)


def parse_stored_release_coverage(
    stored_value: str | None,
    season_number: int | None,
    episode_number: int | None,
) -> ParsedReleaseCoverage:
    """Rebuild release coverage from stored release metadata."""
    if episode_number is not None:
        return ParsedReleaseCoverage(
            season_numbers=(season_number,) if season_number is not None else (),
            episode_number=episode_number,
        )

    if stored_value == "*":
        return ParsedReleaseCoverage(
            season_numbers=(), episode_number=None, is_complete_series=True
        )

    if stored_value:
        season_numbers = tuple(
            int(token) for token in stored_value.split(",") if token.strip().isdigit()
        )
        if season_numbers:
            return ParsedReleaseCoverage(season_numbers=season_numbers, episode_number=None)

    if season_number is not None:
        return ParsedReleaseCoverage(season_numbers=(season_number,), episode_number=None)

    return ParsedReleaseCoverage(season_numbers=(), episode_number=None)


SINGLE_EPISODE_RELEASE_PATTERN = re.compile(
    r"(?:^|[.()\s_]+)S(?P<season>\d{1,2})E(?P<episode>\d{1,3})(?!\d)",
    re.IGNORECASE,
)
FOLLOWUP_EPISODE_TOKEN_PATTERN = re.compile(
    r"^[.()\s_-]*(?:E\d{1,3}|-\s*E?\d{1,3})(?!\d)",
    re.IGNORECASE,
)
ADDITIONAL_EPISODE_TOKEN_PATTERN = re.compile(
    r"(?:^|[.()\s_-]+)E\d{1,3}(?!\d)",
    re.IGNORECASE,
)


def is_exact_single_episode_release(title: str, season_number: int, episode_number: int) -> bool:
    """Return True when the title identifies exactly one requested episode."""
    match = SINGLE_EPISODE_RELEASE_PATTERN.search(title)
    if not match:
        return False

    if int(match.group("season")) != season_number:
        return False
    if int(match.group("episode")) != episode_number:
        return False

    remainder = title[match.end() :]
    if FOLLOWUP_EPISODE_TOKEN_PATTERN.match(remainder):
        return False
    if SINGLE_EPISODE_RELEASE_PATTERN.search(remainder):
        return False
    return not ADDITIONAL_EPISODE_TOKEN_PATTERN.search(remainder)


def is_multi_episode_release(title: str) -> bool:
    """Return True when a title starts at one episode but includes more episodes."""
    match = SINGLE_EPISODE_RELEASE_PATTERN.search(title)
    if not match:
        return False
    remainder = title[match.end() :]
    return bool(
        FOLLOWUP_EPISODE_TOKEN_PATTERN.match(remainder)
        or SINGLE_EPISODE_RELEASE_PATTERN.search(remainder)
        or ADDITIONAL_EPISODE_TOKEN_PATTERN.search(remainder)
    )


def parse_release_episode_keys(title: str) -> tuple[tuple[int, int], ...]:
    """Expand explicit SxxEyy chains/ranges without guessing pack episode counts."""
    keys: set[tuple[int, int]] = set()
    followup = re.compile(
        r"^[.\s_]*(?:(?P<range>-)[.\s_]*E?(?P<end>\d{1,3})|E(?P<next>\d{1,3}))(?!\d)",
        re.IGNORECASE,
    )
    for match in SINGLE_EPISODE_RELEASE_PATTERN.finditer(title):
        season, episode = int(match.group("season")), int(match.group("episode"))
        keys.add((season, episode))
        tail = title[match.end() :]
        while extra := followup.match(tail):
            next_episode = int(extra.group("end") or extra.group("next"))
            if extra.group("range"):
                keys.update(
                    (season, number)
                    for number in range(min(episode, next_episode), max(episode, next_episode) + 1)
                )
            else:
                keys.add((season, next_episode))
            episode = next_episode
            tail = tail[extra.end() :]
    return tuple(sorted(keys))


@dataclass(frozen=True)
class MovieReleaseIdentity:
    title: str | None
    year: int | None


_MOVIE_YEAR_PATTERN = re.compile(
    r"(?:^|[.()\s_\-\[\]])(?P<year>(?:19|20)\d{2})(?:$|[.()\s_\-\[\]])"
)
_MOVIE_QUALITY_TOKEN_PATTERN = re.compile(
    r"(?:^|[.()\s_\-\[\]])(?:720p|1080p|2160p|480p|web(?:-?dl)?|bluray|brrip|hdrip|dvdrip|hdtv|remux|x264|x265|h264|h265|hevc|av1)(?:$|[.()\s_\-\[\]])",
    re.IGNORECASE,
)
_MOVIE_QUALITY_IDENTITY_TOKENS = {
    "480p",
    "720p",
    "1080p",
    "2160p",
    "web",
    "dl",
    "webrip",
    "bluray",
    "brrip",
    "hdrip",
    "dvdrip",
    "hdtv",
    "remux",
    "x264",
    "x265",
    "h264",
    "h265",
    "hevc",
    "av1",
}

_APOSTROPHE_TRANSLATION = str.maketrans("", "", "'`´‘’‛ʻʼʹ′＇ꞌ")


def normalize_movie_title_identity(title: str | None) -> str:
    """Normalize a movie title for release/request identity comparisons."""
    if not title:
        return ""
    normalized = re.sub(r"[\W_]+", " ", title.casefold().translate(_APOSTROPHE_TRANSLATION))
    return " ".join(normalized.split())


def ampersand_title_variants(title: str | None) -> tuple[str, str]:
    """Return a title with each ``&`` spelled as ``and``, and with it dropped.

    Release names use both spellings.  Titles match when any variants are equal,
    so a written ``and`` is never optional.
    """
    title = title or ""
    return title.replace("&", " and "), title.replace("&", " ")


def _movie_title_identities(title: str | None) -> set[str]:
    variants = map(normalize_movie_title_identity, ampersand_title_variants(title))
    return {variant for variant in variants if variant}


def _movie_year_token(token: str) -> int | None:
    if re.fullmatch(r"(?:19|20)\d{2}", token):
        return int(token)
    return None


def _movie_year_after_exact_request_title(
    *, request_title: str | None, release_title: str
) -> tuple[bool, int | None]:
    for expected in _movie_title_identities(request_title):
        expected_tokens = expected.split()
        for release in _movie_title_identities(release_title):
            release_tokens = release.split()
            if release_tokens[: len(expected_tokens)] != expected_tokens:
                continue

            remaining_tokens = release_tokens[len(expected_tokens) :]
            if not remaining_tokens or remaining_tokens[0] in _MOVIE_QUALITY_IDENTITY_TOKENS:
                return (True, None)

            release_year = _movie_year_token(remaining_tokens[0])
            if release_year is not None:
                return (True, release_year)
    return (False, None)


def parse_movie_release_identity(release_title: str) -> MovieReleaseIdentity:
    """Parse the likely movie title/year prefix from a torrent release title."""
    if not release_title:
        return MovieReleaseIdentity(title=None, year=None)

    year_match = _MOVIE_YEAR_PATTERN.search(release_title)
    if year_match:
        title_part = release_title[: year_match.start()]
        return MovieReleaseIdentity(
            title=title_part.strip(" ._-[()]") or None,
            year=int(year_match.group("year")),
        )

    quality_match = _MOVIE_QUALITY_TOKEN_PATTERN.search(release_title)
    if quality_match:
        title_part = release_title[: quality_match.start()]
        return MovieReleaseIdentity(title=title_part.strip(" ._-[()]") or None, year=None)

    return MovieReleaseIdentity(title=release_title.strip(" ._-[()]") or None, year=None)


def movie_release_identity_rejection_reason(
    *,
    request_title: str | None,
    request_year: int | None,
    release_title: str,
) -> str | None:
    """Return a rejection reason when a movie release appears to be the wrong title/year."""
    parsed = parse_movie_release_identity(release_title)
    expected_titles = _movie_title_identities(request_title)
    parsed_titles = _movie_title_identities(parsed.title)
    exact_title_matches, exact_title_release_year = _movie_year_after_exact_request_title(
        request_title=request_title, release_title=release_title
    )

    if exact_title_matches:
        if (
            request_year is not None
            and exact_title_release_year is not None
            and exact_title_release_year != request_year
        ):
            return (
                "Movie identity mismatch: release year "
                f"{exact_title_release_year} does not match request year {request_year}"
            )
        return None

    if expected_titles and parsed_titles and expected_titles.isdisjoint(parsed_titles):
        return (
            "Movie identity mismatch: release title "
            f"'{parsed.title}' does not match request title '{request_title}'"
        )

    if request_year is not None and parsed.year is not None and parsed.year != request_year:
        return (
            "Movie identity mismatch: release year "
            f"{parsed.year} does not match request year {request_year}"
        )

    return None


def tv_release_identity_rejection_reason(
    *, request_title: str | None, request_year: int | None, release_title: str
) -> str | None:
    """Reject TV results whose leading show title or explicit year is wrong."""
    # Release names spell an ampersand as ``and`` (for example, ``Georgie And
    # Mandys...``), while request metadata commonly retains ``&``.
    expected_tokens = normalize_movie_title_identity(
        (request_title or "").replace("&", " and ")
    ).split()
    parsed_title = parse_release_title_identity(release_title)
    release_tokens = normalize_movie_title_identity(
        (parsed_title or "").replace("&", " and ")
    ).split()
    for suffix in (
        ["the", "complete", "series"],
        ["complete", "series"],
        ["all", "seasons"],
        ["complete", "seasons"],
        ["complete"],
    ):
        if release_tokens[-len(suffix) :] == suffix and release_tokens != expected_tokens:
            release_tokens = release_tokens[: -len(suffix)]
            break
    parsed_year = _movie_year_token(release_tokens[-1]) if release_tokens else None
    if parsed_year is not None:
        release_tokens = release_tokens[:-1]
    matches_title = bool(expected_tokens) and release_tokens == expected_tokens
    if not matches_title and expected_tokens and request_year is not None:
        from app.siftarr.config import get_settings

        key = f"{' '.join(expected_tokens)}|{request_year}"
        aliases = get_settings().trusted_tv_title_aliases.get(key, [])
        matches_title = any(
            release_tokens == normalize_movie_title_identity(alias.replace("&", " and ")).split()
            for alias in aliases
        )
    if not matches_title:
        return f"TV identity mismatch: release title does not match request title '{request_title}'"

    if request_year is not None and parsed_year is not None and parsed_year != request_year:
        return (
            "TV identity mismatch: release year "
            f"{parsed_year} does not match request year {request_year}"
        )
    return None


_SEASON_EPISODE_PATTERNS = [
    re.compile(r"(?:^|[.()\s_]+)S(\d{1,2})E(\d{1,3})(?![0-9])", re.IGNORECASE),
]

_SEASON_RANGE_PATTERNS = [
    re.compile(r"(?:^|[.()\s_]+)S(\d{1,2})\s*-\s*S?(\d{1,2})(?![0-9Ee])", re.IGNORECASE),
    re.compile(
        r"(?:^|[.()\s_]+)Season[.\s]?(\d{1,2})\s*-\s*(?:Season[.\s]?)?(\d{1,2})(?![0-9])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[.()\s_]+)Seasons?[.\s]+(\d{1,2})\s+(?:thru|through)\s+(?:Seasons?[.\s]?)?(\d{1,2})(?![0-9])",
        re.IGNORECASE,
    ),
]

_SEASON_PACK_PATTERNS = [
    re.compile(r"(?:^|[.()\s_-]+)S(\d{1,2})(?![0-9Ee])", re.IGNORECASE),
    re.compile(r"(?:^|[.()\s_-]+)Season[.\s]?(\d{1,2})(?![0-9])", re.IGNORECASE),
]

_COMPLETE_SERIES_PATTERNS = [
    re.compile(
        r"(?:^|[.()\s_]+)(?:The[.()\s_]+)?Complete[.()\s_]+Series(?:$|[.()\s_]+)", re.IGNORECASE
    ),
    re.compile(r"(?:^|[.()\s_]+)All[.()\s_]+Seasons?(?:$|[.()\s_]+)", re.IGNORECASE),
    re.compile(r"(?:^|[.()\s_]+)Complete[.()\s_]+Seasons?(?:$|[.()\s_]+)", re.IGNORECASE),
    re.compile(r"(?:^|[.()\s_]+)Complete(?:$|[.()\s_]+)", re.IGNORECASE),
]


def _expand_season_range(start: int, end: int) -> tuple[int, ...]:
    step = 1 if end >= start else -1
    return tuple(range(start, end + step, step))


def _append_unique(numbers: list[int], values: tuple[int, ...]) -> None:
    for value in values:
        if value not in numbers:
            numbers.append(value)


def _is_complete_series_match(title: str, season_numbers: tuple[int, ...]) -> bool:
    if not any(pattern.search(title) for pattern in _COMPLETE_SERIES_PATTERNS):
        return False

    return len(season_numbers) != 1


def parse_release_title_identity(release_title: str) -> str | None:
    """Return the leading series/movie title of a release or torrent name.

    TV releases are cut at the first season/episode marker; anything else falls
    back to the movie title/year parser.  Returns ``None`` when nothing usable
    remains.
    """
    if not release_title:
        return None

    starts = [
        match.start()
        for pattern in (
            *_SEASON_EPISODE_PATTERNS,
            *_SEASON_RANGE_PATTERNS,
            *_SEASON_PACK_PATTERNS,
        )
        if (match := pattern.search(release_title)) is not None
    ]
    if starts:
        prefix = release_title[: min(starts)].strip(" ._-[()]")
        if prefix:
            return prefix

    return parse_movie_release_identity(release_title).title


def parse_release_coverage(title: str) -> ParsedReleaseCoverage:
    """Parse season coverage and episode details from a release title."""
    if not title:
        return ParsedReleaseCoverage(season_numbers=(), episode_number=None)

    for pattern in _SEASON_EPISODE_PATTERNS:
        match = pattern.search(title)
        if match:
            return ParsedReleaseCoverage(
                season_numbers=(int(match.group(1)),),
                episode_number=int(match.group(2)),
            )

    matches: list[tuple[int, int, tuple[int, ...]]] = []
    for pattern in _SEASON_RANGE_PATTERNS:
        for match in pattern.finditer(title):
            matches.append(
                (
                    match.start(),
                    0,
                    _expand_season_range(int(match.group(1)), int(match.group(2))),
                )
            )

    for pattern in _SEASON_PACK_PATTERNS:
        for match in pattern.finditer(title):
            matches.append((match.start(), 1, (int(match.group(1)),)))

    season_numbers: list[int] = []
    for _, _, numbers in sorted(matches):
        _append_unique(season_numbers, numbers)

    parsed_season_numbers = tuple(season_numbers)

    return ParsedReleaseCoverage(
        season_numbers=parsed_season_numbers,
        episode_number=None,
        is_complete_series=_is_complete_series_match(title, parsed_season_numbers),
    )


cached_parse_release_coverage = functools.lru_cache(maxsize=4096)(parse_release_coverage)
"""Cached wrapper to avoid repeated parsing of identical release titles."""


def episode_numbers_from_title(title: str, season_number: int) -> set[int]:
    """Return explicit multi-episode numbers from an episode release title."""
    match = re.search(r"\bS(?P<season>\d{1,2})E(?P<episode>\d{1,3})", title, re.I)
    if match is None or int(match.group("season")) != season_number:
        return set()
    numbers = {int(match.group("episode"))}
    tail = title[match.end() :]
    # The lookahead keeps a resolution such as "- 1080p" from reading as a range.
    tail_match = re.match(r"(?:(?:E\d{1,3}|-\s*E?\d{1,3}(?![0-9pi])))+", tail, re.I)
    if tail_match is None:
        return numbers
    previous = numbers.copy()
    for token in re.finditer(r"(?P<range>-\s*E?|E)(?P<number>\d{1,3})", tail_match.group(0), re.I):
        number = int(token.group("number"))
        if token.group("range").lstrip().startswith("-"):
            numbers.update(range(min(previous), number + 1))
        else:
            numbers.add(number)
        previous = numbers.copy()
    return numbers


def named_episode_numbers(title: str) -> set[int]:
    """Return the episode numbers an episode release names; empty for packs."""
    coverage = cached_parse_release_coverage(title)
    if coverage.episode_number is None or coverage.season_number is None:
        return set()
    return episode_numbers_from_title(title, coverage.season_number) | {coverage.episode_number}


def aired_after(air_date: date | None, grabbed_on: date | None) -> bool:
    """Return whether an episode aired after a torrent was picked.

    A season or series pack picked before an episode aired cannot contain it.
    """
    return air_date is not None and grabbed_on is not None and air_date > grabbed_on


def title_covers_episode(title: str, season_number: int, episode_number: int) -> bool:
    """Return whether a release title covers this episode. Unparsed titles cover nothing."""
    coverage = cached_parse_release_coverage(title)
    if coverage.episode_number is not None:
        return coverage.season_number == season_number and episode_number in named_episode_numbers(
            title
        )
    return coverage.is_complete_series or season_number in coverage.season_numbers
