import asyncio
import hashlib
import json
import logging
import re
import time as time_module
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx
from pydantic import BaseModel

from app.siftarr.config import Settings, get_settings
from app.siftarr.services.utils.http_client import get_shared_client

logger = logging.getLogger(__name__)

_APOSTROPHE_TRANSLATION = str.maketrans("", "", "'`´‘’‛ʻʼʹ′＇ꞌ")
_TV_SEASON_STRATEGY = "title_sxx"
ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
CancellationCheck = Callable[[], bool]

# ── Search result cache ──────────────────────────────────────────────
# LRU cache keyed by params hash, with TTL.  Only caches non-manual
# (automatic decision pipeline) searches.
_search_cache: OrderedDict[str, tuple[float, ProwlarrSearchResult]] = OrderedDict()
_RESOLUTION_PATTERNS = (
    (re.compile(r"2160[pP]|4[kK]", re.IGNORECASE), "2160p"),
    (re.compile(r"1080[pP]", re.IGNORECASE), "1080p"),
    (re.compile(r"720[pP]", re.IGNORECASE), "720p"),
    (re.compile(r"480[pP]", re.IGNORECASE), "480p"),
)
_CODEC_PATTERNS = (
    (re.compile(r"x265|265|HEVC", re.IGNORECASE), "x265"),
    (re.compile(r"x264|264|AVC", re.IGNORECASE), "x264"),
    (re.compile(r"VP9", re.IGNORECASE), "VP9"),
    (re.compile(r"VP10|AV1", re.IGNORECASE), "AV1"),
)
_RELEASE_GROUP_PATTERNS = (
    re.compile(r"-(?P<group>[A-Za-z0-9]+)$"),
    re.compile(r"\.(?P<group>[A-Za-z0-9]+)$"),
)


def _search_cache_key(params: dict) -> str:
    """Deterministic cache key from a search-params dict."""
    raw = json.dumps(params, sort_keys=True, default=str)
    return hashlib.md5(raw.encode()).hexdigest()


def _cache_get(key: str, settings: Settings) -> ProwlarrSearchResult | None:
    if key not in _search_cache:
        return None
    timestamp, result = _search_cache[key]
    if time_module.monotonic() - timestamp > settings.prowlarr_search_cache_ttl_seconds:
        del _search_cache[key]
        return None
    # Move to end (most-recently used)
    _search_cache.move_to_end(key)
    return result


def _cache_set(key: str, result: ProwlarrSearchResult, settings: Settings) -> None:
    while len(_search_cache) >= settings.prowlarr_search_cache_max_entries:
        _search_cache.popitem(last=False)  # evict LRU
    _search_cache[key] = (time_module.monotonic(), result)


def clear_search_cache() -> None:
    """Invalidate the entire search result cache."""
    _search_cache.clear()


class ProwlarrRelease(BaseModel):
    """Represents a release from Prowlarr."""

    title: str
    size: int  # bytes
    seeders: int
    leechers: int
    download_url: str
    magnet_url: str | None = None
    info_hash: str | None = None
    guid: str | None = None
    indexer: str
    publish_date: datetime | None = None
    resolution: str | None = None
    codec: str | None = None
    release_group: str | None = None
    uploaded_by: str | None = None
    files: int | None = None
    file_paths: tuple[str, ...] | None = None
    file_metadata_observed_at: datetime | None = None
    seeders_observed_at: datetime | None = None


class ProwlarrSearchResult(BaseModel):
    """Result from Prowlarr search."""

    releases: list[ProwlarrRelease]
    query_time_ms: int
    error: str | None = None
    offset: int | None = None
    page_size: int | None = None
    page_count: int | None = None
    is_short_page: bool | None = None
    query_strategy: str | None = None
    source: str | None = None
    hit_limit: bool = False
    # A query failed but others returned releases: the results are incomplete.
    warning: str | None = None


class ProwlarrService:
    """Service for interacting with Prowlarr API."""

    # httpx applies READ_TIMEOUT_SECONDS to each read, so a response that trickles
    # never trips it. Prowlarr answers only after all indexers have, so a slow
    # indexer may use the whole read timeout before the first byte; the total
    # allows that again for the transfer.
    READ_TIMEOUT_SECONDS = 60.0
    TOTAL_TIMEOUT_SECONDS = 120.0

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = str(self.settings.prowlarr_url).rstrip("/")
        self.api_key = self.settings.prowlarr_api_key

    def _get_headers(self) -> dict[str, str]:
        return {"X-Api-Key": self.api_key or ""}

    @staticmethod
    def _release_page_signature(
        releases: list[ProwlarrRelease],
    ) -> tuple[tuple[str, str, str, int], ...]:
        """Return a stable signature for detecting repeated paginated pages."""
        return tuple(
            (
                release.guid or release.info_hash or release.title,
                release.title,
                release.indexer,
                release.size,
            )
            for release in releases
        )

    @staticmethod
    def _release_key(release: ProwlarrRelease) -> str:
        """Return a stable release key for sweep-level deduplication."""
        if release.guid:
            return f"guid:{release.guid.lower()}"
        if release.info_hash:
            return f"ih:{release.info_hash.lower()}"
        return f"title:{release.indexer.lower()}:{release.title.lower()}:{release.size}"

    def _parse_release_info(self, release: dict) -> ProwlarrRelease:
        """Parse a release from Prowlarr response."""
        # Parse title for resolution, codec, release group
        title = release.get("title", "")
        resolution = self._extract_resolution(title)
        codec = self._extract_codec(title)
        release_group = release.get("releaseGroup") or self._extract_release_group(title)
        uploaded_by = release.get("uploadedBy") or release.get("uploader")
        files = None
        for key in ("files", "fileCount", "filesCount", "file_count", "numFiles", "numberOfFiles"):
            candidate = release.get(key)
            if candidate is not None:
                if (
                    isinstance(candidate, int)
                    and not isinstance(candidate, bool)
                    and candidate >= 0
                ):
                    files = candidate
                break
        raw_paths = release.get("filePaths")
        file_paths = None
        if isinstance(raw_paths, list) and all(isinstance(path, str) for path in raw_paths):
            safe_paths = tuple(path for path in raw_paths if path and len(path) <= 4096)
            if len(safe_paths) == len(raw_paths) and len(safe_paths) <= 10_000:
                file_paths = safe_paths
        observed_at = datetime.now(UTC) if files is not None or file_paths is not None else None

        # Usenet has no swarm. Without an observation time, a zero count means unknown.
        is_usenet = str(release.get("protocol", "")).lower() == "usenet"
        seeders = None if is_usenet else release.get("seeders")

        return ProwlarrRelease(
            title=title,
            size=release.get("size", 0),
            seeders=seeders or 0,
            leechers=release.get("leechers", 0),
            download_url=release.get("downloadUrl", ""),
            magnet_url=release.get("magnetUrl"),
            info_hash=release.get("infoHash"),
            guid=release.get("guid"),
            indexer=release.get("indexer", "unknown"),
            publish_date=self._parse_date(release.get("publishDate")),
            resolution=resolution,
            codec=codec,
            release_group=release_group,
            uploaded_by=uploaded_by,
            files=files,
            file_paths=file_paths,
            file_metadata_observed_at=observed_at,
            seeders_observed_at=datetime.now(UTC) if seeders is not None else None,
        )

    @staticmethod
    def _normalize_search_title(title: str) -> str:
        """Strip ASCII/Unicode apostrophes for broader indexer matching."""
        normalized = title.translate(_APOSTROPHE_TRANSLATION)
        return " ".join(normalized.split())

    @staticmethod
    def _title_parts(title: str | None) -> list[str]:
        """Return the normalized, stripped title as a query part list (empty if blank)."""
        if title:
            title = ProwlarrService._normalize_search_title(title)
        return [title.strip()] if title and title.strip() else []

    @staticmethod
    def _build_movie_query(title: str | None, tmdbid: int, year: int | None = None) -> str:
        """Build a Prowlarr movie query with metadata tokens in the query string."""
        parts = ProwlarrService._title_parts(title)
        parts.append(f"{{tmdbid:{tmdbid}}}")
        if year is not None:
            parts.append(f"{{year:{year}}}")
        return " ".join(parts)

    @staticmethod
    def _build_movie_title_query(title: str | None, year: int | None = None) -> str:
        """Build a plain title-based movie query for fallback searches."""
        parts = ProwlarrService._title_parts(title)
        if year is not None:
            parts.append(str(year))
        return " ".join(parts)

    @staticmethod
    def _build_tv_query(
        title: str | None,
        tvdbid: int,
        season: int | None = None,
        episode: int | None = None,
        year: int | None = None,
    ) -> str:
        """Build a Prowlarr TV query with metadata tokens in the query string."""
        parts = ProwlarrService._title_parts(title)
        parts.append(f"{{tvdbid:{tvdbid}}}")
        if season is not None:
            parts.append(f"{{season:{season}}}")
        if episode is not None:
            parts.append(f"{{episode:{episode}}}")
        if year is not None:
            parts.append(f"{{year:{year}}}")
        return " ".join(parts)

    @staticmethod
    def _build_tv_title_query(
        title: str | None,
        season: int | None = None,
        episode: int | None = None,
        year: int | None = None,
    ) -> str:
        """Build a plain title-based TV query for fallback searches."""
        parts = ProwlarrService._title_parts(title)
        if season is not None and episode is not None:
            parts.append(f"S{season:02d}E{episode:02d}")
        elif season is not None:
            parts.append(f"S{season:02d}")
        if year is not None:
            parts.append(str(year))
        return " ".join(parts)

    async def _search(
        self,
        params: dict,
        cacheable: bool = True,
    ) -> ProwlarrSearchResult:
        """Execute a Prowlarr search request and normalize results.

        Args:
            params: Prowlarr API search parameters.
            cacheable: If True (default), the result may be cached and
                a cached response may be returned.  Manual/dashboard
                searches should pass ``cacheable=False``.
        """
        start_time = time_module.time()
        endpoint = f"{self.base_url}/api/v1/search"
        headers = self._get_headers()

        use_cache = cacheable and not self.settings.siftarr_disable_search_cache

        # ── Cache check ──────────────────────────────────────────────
        if use_cache:
            cache_key = _search_cache_key(params)
            cached = _cache_get(cache_key, self.settings)
            if cached is not None:
                logger.info(
                    "Prowlarr search results loaded: source=cache type=%s query=%s categories=%s count=%s",
                    params.get("type"),
                    params.get("query"),
                    params.get("categories"),
                    len(cached.releases),
                )
                return cached.model_copy(update={"source": "cache"})

        logger.debug(
            "Prowlarr search request: type=%s query=%s categories=%s",
            params.get("type"),
            params.get("query"),
            params.get("categories"),
        )

        releases = []
        error_message = None
        client = await get_shared_client()
        try:
            async with asyncio.timeout(self.TOTAL_TIMEOUT_SECONDS):
                response = await client.get(
                    endpoint,
                    headers=headers,
                    params=params,
                    timeout=self.READ_TIMEOUT_SECONDS,
                )
            if response.status_code == 200:
                results = response.json()
                for release_data in self._extract_release_items(results):
                    releases.append(self._parse_release_info(release_data))
                logger.debug(
                    "Prowlarr search response: type=%s query=%s releases=%s elapsed_ms=%s",
                    params.get("type"),
                    params.get("query"),
                    len(releases),
                    int((time_module.time() - start_time) * 1000),
                )

                # ── Cache successful responses only ──────────────────
                if use_cache:
                    result_to_cache = ProwlarrSearchResult(
                        releases=releases,
                        query_time_ms=int((time_module.time() - start_time) * 1000),
                        error=None,
                        source="prowlarr",
                    )
                    _cache_set(cache_key, result_to_cache, self.settings)
            else:
                error_message = f"HTTP {response.status_code}"
                logger.warning(
                    "Prowlarr search failed: type=%s query=%s status_code=%s",
                    params.get("type"),
                    params.get("query"),
                    response.status_code,
                )
        except TimeoutError:
            error_message = f"Prowlarr did not finish within {self.TOTAL_TIMEOUT_SECONDS:g} s"
            logger.warning(
                "Prowlarr search timed out: type=%s query=%s",
                params.get("type"),
                params.get("query"),
            )
        except httpx.ReadTimeout:
            error_message = f"Prowlarr sent nothing for {self.READ_TIMEOUT_SECONDS:g} s"
            logger.warning(
                "Prowlarr search timed out: type=%s query=%s",
                params.get("type"),
                params.get("query"),
            )
        except httpx.RequestError as e:
            error_message = f"Request error: {str(e) or type(e).__name__}"
            logger.exception(
                "Prowlarr search request error: type=%s query=%s",
                params.get("type"),
                params.get("query"),
            )
        except json.JSONDecodeError:
            releases = []
            error_message = "Invalid response"
            logger.exception(
                "Prowlarr search returned invalid JSON: type=%s query=%s",
                params.get("type"),
                params.get("query"),
            )

        return ProwlarrSearchResult(
            releases=releases,
            query_time_ms=int((time_module.time() - start_time) * 1000),
            error=error_message,
            source="prowlarr",
        )

    @staticmethod
    def _extract_release_items(payload: object) -> list[dict[str, Any]]:
        """Normalize different Prowlarr search response shapes into release items."""
        if not isinstance(payload, list):
            return []

        releases: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            item = cast(dict[str, Any], item)
            nested_releases = item.get("releases")
            if isinstance(nested_releases, list):
                releases.extend(r for r in nested_releases if isinstance(r, dict))
                continue
            if item.get("title") and (
                item.get("downloadUrl") or item.get("guid") or item.get("magnetUrl")
            ):
                releases.append(item)

        return releases

    def _extract_resolution(self, title: str) -> str | None:
        """Extract resolution from release title."""
        for pattern, resolution in _RESOLUTION_PATTERNS:
            if pattern.search(title):
                return resolution
        return None

    def _extract_codec(self, title: str) -> str | None:
        """Extract codec from release title."""
        for pattern, codec in _CODEC_PATTERNS:
            if pattern.search(title):
                return codec
        return None

    def _extract_release_group(self, title: str) -> str | None:
        """Extract release group from title."""
        # Common pattern: Title-Y ReleaseGroup or Title.RELEASEGROUP
        for pattern in _RELEASE_GROUP_PATTERNS:
            match = pattern.search(title)
            if match:
                return match.group("group")
        return None

    def _parse_date(self, date_str: str | None) -> datetime | None:
        """Parse date string to datetime."""
        if not date_str:
            return None
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError, AttributeError:
            return None

    async def search_text(self, query: str, category: int) -> ProwlarrSearchResult:
        """Run an uncached plain-text search in one category."""
        params = {
            "type": "search",
            "query": self._normalize_search_title(query),
            "categories": [category],
        }
        return await self._search(params, cacheable=False)

    async def search_by_tmdbid(
        self,
        tmdbid: int,
        title: str | None = None,
        year: int | None = None,
        categories: list[int] | None = None,
        cacheable: bool = True,
    ) -> ProwlarrSearchResult:
        """
        Search for movie releases by TMDB ID.

        Args:
            tmdbid: The TMDB ID to search for
            categories: Optional list of category IDs (default: [2000] for movies)
            cacheable: Whether the result may be cached (default True).
                Pass False for manual/dashboard searches.

        Returns:
            ProwlarrSearchResult with list of releases
        """
        if categories is None:
            categories = [2000]  # Movies

        metadata_params = {
            "type": "movie",
            "query": self._build_movie_query(title, tmdbid, year),
            "categories": categories,
        }
        metadata_result = await self._search(metadata_params, cacheable=cacheable)
        if metadata_result.releases or not title:
            return metadata_result

        fallback_params = {
            "type": "search",
            "query": self._build_movie_title_query(title, year),
            "categories": categories,
        }
        fallback_result = await self._search(fallback_params, cacheable=cacheable)
        fallback_result.query_time_ms += metadata_result.query_time_ms
        return fallback_result

    async def search_by_tvdbid(
        self,
        tvdbid: int,
        title: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        year: int | None = None,
        categories: list[int] | None = None,
        cacheable: bool = True,
    ) -> ProwlarrSearchResult:
        """
        Search for TV releases by TVDB ID.

        Args:
            tvdbid: The TVDB ID to search for
            season: Optional season number (for season pack)
            episode: Optional episode number (for single episode)
            categories: Optional list of category IDs (default: [5000] for TV)
            cacheable: Whether the result may be cached (default True).
                Pass False for manual/dashboard searches.

        Returns:
            ProwlarrSearchResult with list of releases
        """
        if categories is None:
            categories = [5000]  # TV

        metadata_params = {
            "type": "tvsearch",
            "query": self._build_tv_query(title, tvdbid, season, episode, year),
            "categories": categories,
        }
        metadata_result = await self._search(metadata_params, cacheable=cacheable)
        if title and metadata_result.releases:
            from app.siftarr.services.releases.release_parser import (
                tv_release_identity_rejection_reason,
            )

            # Unrelated metadata hits must not suppress the title-query fallback.
            # Copy rather than mutate a result potentially held in the search cache.
            matching = [
                release
                for release in metadata_result.releases
                if not tv_release_identity_rejection_reason(
                    request_title=title, request_year=year, release_title=release.title
                )
            ]
            metadata_result = metadata_result.model_copy(update={"releases": matching})
        if metadata_result.releases or not title:
            return metadata_result

        # Broad search (no season, no episode) requires multiple query strategies
        if season is None and episode is None:
            return await self._broad_tv_search(
                title,
                categories,
                metadata_result.query_time_ms,
                cacheable=cacheable,
            )

        fallback_params = {
            "type": "search",
            "query": self._build_tv_title_query(title, season, episode, year),
            "categories": categories,
        }
        fallback_result = await self._search(fallback_params, cacheable=cacheable)
        fallback_result.query_time_ms += metadata_result.query_time_ms
        return fallback_result

    async def search_tv_episode_exact(
        self,
        title: str,
        season: int,
        episode: int,
        categories: list[int] | None = None,
        cacheable: bool = True,
        request_id: int | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> ProwlarrSearchResult:
        """Search one exact normalized SxxEyy TV episode query."""
        if categories is None:
            categories = [5000]
        params = {
            "type": "search",
            "query": self._build_tv_title_query(title, season, episode),
            "categories": categories,
        }
        result = await self._search(params, cacheable=cacheable)
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "exact_episode_search",
                    "percent": 68,
                    "message": f"Exact episode search S{season:02d}E{episode:02d} returned {len(result.releases)} release(s).",
                    "detail": params["query"],
                }
            )
        logger.info(
            "TV exact episode search loaded: request_id=%s title=%s season=%s episode=%s count=%s source=%s",
            request_id,
            title,
            season,
            episode,
            len(result.releases),
            result.source or "prowlarr",
        )
        return result

    async def search_tv_packs_broad(
        self,
        title: str,
        categories: list[int] | None = None,
        cacheable: bool = True,
        request_id: int | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> ProwlarrSearchResult:
        """Search once for broad TV pack candidates by show title."""
        if categories is None:
            categories = [5000]
        params = {
            "type": "search",
            "query": self._normalize_search_title(title),
            "categories": categories,
        }
        result = await self._search(params, cacheable=cacheable)
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "broad_tv_pack_search",
                    "percent": 58,
                    "message": f"Broad TV pack query returned {len(result.releases)} release(s).",
                    "detail": params["query"],
                }
            )
        logger.info(
            "TV broad pack search loaded: request_id=%s title=%s count=%s source=%s",
            request_id,
            title,
            len(result.releases),
            result.source or "prowlarr",
        )
        return result

    async def search_tv_season_page(
        self,
        title: str,
        season: int,
        offset: int = 0,
        categories: list[int] | None = None,
        cacheable: bool = True,
        request_id: int | None = None,
    ) -> ProwlarrSearchResult:
        """Search one page of the canonical TV season query at a caller-controlled offset."""
        if categories is None:
            categories = [5000]

        strategy = _TV_SEASON_STRATEGY
        query = self._build_tv_title_query(title, season)
        # Confirmed with IPTorrents via Prowlarr: the indexer returns pages of up
        # to 100 releases selected by ``offset`` and ignores/does not need a
        # caller-provided ``limit``.  Keep the request offset-only so Siftarr's
        # page size setting controls offset increments and short-page stopping.
        params = {
            "type": "search",
            "query": query,
            "categories": categories,
            "offset": offset,
        }
        result = await self._search(params, cacheable=cacheable)
        page_size = self.settings.prowlarr_tv_page_size
        result.offset = offset
        result.page_size = page_size
        result.page_count = len(result.releases)
        result.is_short_page = len(result.releases) < page_size
        result.query_strategy = strategy
        logger.info(
            "TV season page received: request_id=%s title=%s season=%s strategy=%s offset=%s count=%s page_size=%s short_page=%s source=%s",
            request_id,
            title,
            season,
            strategy,
            offset,
            len(result.releases),
            page_size,
            result.is_short_page,
            result.source or "prowlarr",
        )
        return result

    async def search_tv_season_sweep(
        self,
        title: str,
        season: int,
        categories: list[int] | None = None,
        cacheable: bool = True,
        request_id: int | None = None,
        progress_callback: ProgressCallback | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> ProwlarrSearchResult:
        """Run the paginated TV season query until Prowlarr is exhausted."""
        if categories is None:
            categories = [5000]

        page_size = self.settings.prowlarr_tv_page_size
        max_pages = self.settings.prowlarr_tv_max_pages_per_strategy
        total_query_time_ms = 0
        all_releases: list[ProwlarrRelease] = []
        pages_searched = 0
        hit_limit = False
        page_error: str | None = None
        seen_release_keys: set[str] = set()

        logger.info(
            "TV season sweep started: request_id=%s title=%s season=%s source=prowlarr page_size=%s",
            request_id,
            title,
            season,
            page_size,
        )
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "season_query",
                    "percent": 20,
                    "message": f"Searching season {season} with one normalized season query…",
                    "subtitle": f"Page size {page_size}; stopping on duplicates or short pages.",
                }
            )

        strategy = _TV_SEASON_STRATEGY

        async def stop(reason: str) -> None:
            if progress_callback is not None:
                await progress_callback(
                    {
                        "phase": "season_stop",
                        "percent": 45,
                        "message": reason,
                        "detail": f"{len(all_releases)} unique release(s) kept.",
                    }
                )

        page = 0
        seen_page_signatures: set[tuple[tuple[str, str, str, int], ...]] = set()
        while pages_searched < max_pages:
            if cancellation_check is not None and cancellation_check():
                await stop(f"Cancelled season {season} after {pages_searched} page(s).")
                break
            result = await self.search_tv_season_page(
                title,
                season,
                offset=page * page_size,
                categories=categories,
                cacheable=cacheable,
                request_id=request_id,
            )
            pages_searched += 1
            total_query_time_ms += result.query_time_ms
            page_signature = self._release_page_signature(result.releases)
            if result.releases and page_signature in seen_page_signatures:
                hit_limit = True
                await stop(f"Stopped season {season}: repeated page at offset {result.offset}.")
                logger.warning(
                    "TV season sweep stopped on repeated page: request_id=%s title=%s season=%s strategy=%s offset=%s count=%s source=%s",
                    request_id,
                    title,
                    season,
                    strategy,
                    result.offset,
                    len(result.releases),
                    result.source or "prowlarr",
                )
                break
            seen_page_signatures.add(page_signature)

            new_releases: list[ProwlarrRelease] = []
            for release in result.releases:
                release_key = self._release_key(release)
                if release_key in seen_release_keys:
                    continue
                seen_release_keys.add(release_key)
                new_releases.append(release)

            if result.releases and not new_releases:
                hit_limit = True
                await stop(f"Stopped season {season}: page had no new releases.")
                logger.warning(
                    "TV season sweep stopped on page with no new releases: request_id=%s title=%s season=%s strategy=%s offset=%s count=%s source=%s",
                    request_id,
                    title,
                    season,
                    strategy,
                    result.offset,
                    len(result.releases),
                    result.source or "prowlarr",
                )
                break

            all_releases.extend(new_releases)
            page_error = result.error
            if result.error or result.is_short_page:
                reason = "error" if result.error else "short page"
                await stop(f"Stopped season {season}: {reason} after {pages_searched} page(s).")
                break
            page += 1
        else:
            hit_limit = True
            await stop(f"Stopped season {season}: max page limit reached.")
            logger.warning(
                "TV season sweep stopped at max pages: request_id=%s title=%s season=%s strategy=%s max_pages=%s pages_searched=%s page_size=%s source=prowlarr",
                request_id,
                title,
                season,
                strategy,
                max_pages,
                pages_searched,
                page_size,
            )

        logger.info(
            "TV season sweep done: request_id=%s title=%s season=%s total_results=%s elapsed_ms=%s source=prowlarr",
            request_id,
            title,
            season,
            len(all_releases),
            total_query_time_ms,
        )
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "season_done",
                    "percent": 55,
                    "message": f"Season {season} sweep loaded {len(all_releases)} unique release(s).",
                    "subtitle": f"{pages_searched} page(s) searched.",
                }
            )
        return ProwlarrSearchResult(
            releases=all_releases,
            query_time_ms=total_query_time_ms,
            error=None if all_releases else page_error,
            warning=page_error if all_releases else None,
            page_size=page_size,
            page_count=len(all_releases),
            source="prowlarr",
            hit_limit=hit_limit,
        )

    async def _broad_tv_search(
        self,
        title: str,
        categories: list[int],
        metadata_query_time_ms: int,
        cacheable: bool = True,
    ) -> ProwlarrSearchResult:
        """Execute multiple query strategies concurrently and aggregate results.

        Runs 3 title queries concurrently, deduplicates by
        ``download_url``, and gracefully handles individual query failures.

        Args:
            title: Show title
            categories: Category IDs
            metadata_query_time_ms: Time spent on metadata query
            cacheable: Whether individual searches may use cached results.

        Returns:
            ProwlarrSearchResult with all unique releases found
        """
        # Normalize title and build query strategies
        title = self._normalize_search_title(title)
        title_queries = [
            f"{title} S01-".strip(),  # e.g. "The Mentalist S01-"
            f"{title} complete".strip(),  # e.g. "The Mentalist complete"
            f"{title} season 1-".strip(),  # e.g. "The Mentalist season 1-"
        ]

        seen_urls: set[str] = set()
        all_releases: list[ProwlarrRelease] = []
        total_query_time_ms = metadata_query_time_ms

        async def _search_single(query: str) -> ProwlarrSearchResult:
            params = {"type": "search", "query": query, "categories": categories}
            return await self._search(params, cacheable=cacheable)

        results = await asyncio.gather(
            *(_search_single(q) for q in title_queries),
            return_exceptions=True,
        )

        for result in results:
            if not isinstance(result, ProwlarrSearchResult):
                logger.warning("Broad TV search query failed: %s", result)
                continue
            total_query_time_ms += result.query_time_ms

            for release in result.releases:
                if release.download_url not in seen_urls:
                    seen_urls.add(release.download_url)
                    all_releases.append(release)

        return ProwlarrSearchResult(
            releases=all_releases,
            query_time_ms=total_query_time_ms,
            error=None if all_releases else "No releases found",
        )
