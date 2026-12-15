"""Normalization helpers for Chrome history timeline ingestion."""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlparse, urlunparse

WINDOWS_TO_UNIX_EPOCH_SECONDS = 11644473600
BURST_WINDOW_SECONDS = 30 * 60.0
NOISE_PATH_TOKENS = (
    "login",
    "signin",
    "sign-in",
    "auth",
    "oauth",
    "callback",
    "redirect",
    "payment",
    "checkout",
)
NOISE_TITLE_TOKENS = (
    "sign in",
    "login",
    "redirecting",
    "callback",
    "payment",
    "checkout",
)


def chrome_time_to_unix_seconds(value: int | float | str | None) -> float:
    """Convert Chrome/WebKit microseconds since 1601 into Unix seconds."""

    if value in (None, "", 0, "0"):
        return 0.0
    return max(0.0, (int(value) - WINDOWS_TO_UNIX_EPOCH_SECONDS * 1_000_000) / 1_000_000)


def unix_seconds_to_chrome_time(value: int | float) -> int:
    """Convert Unix seconds into Chrome/WebKit microseconds since 1601."""

    # Apply the epoch shift as an integer to preserve the exact microsecond.
    return math.ceil(value * 1_000_000) + WINDOWS_TO_UNIX_EPOCH_SECONDS * 1_000_000


_UNREAD_COUNT_PREFIX = re.compile(r"^(?:\(\d+\)\s*)+")


def normalize_title(value: str | None) -> str:
    """Return a whitespace-normalized title string.

    Strips leading unread-count prefixes such as ``(46)`` that many web apps
    (Discord, Gmail, Slack, …) prepend to the page title — those numbers churn
    on every notification and would otherwise prevent burst-merging the same
    page across visits.
    """

    collapsed = " ".join(str(value or "").split()).strip()
    if not collapsed:
        return collapsed
    return _UNREAD_COUNT_PREFIX.sub("", collapsed).strip()


def normalize_domain(url: str) -> str:
    """Return a normalized hostname for a URL."""

    try:
        hostname = urlparse(str(url or "")).hostname or ""
    except ValueError:
        return ""
    return hostname.lower().removeprefix("www.")


def canonicalize_url(url: str) -> str:
    """Return a stable URL used for display and burst grouping.

    The canonical form intentionally drops fragments so client-side state churn
    does not create a new timeline item for every in-page update.
    """

    original = str(url or "").strip()
    hostname = normalize_domain(original)
    if not hostname or not original.lower().startswith(("http://", "https://")):
        return original
    parsed = urlparse(original)
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    query = parsed.query
    return urlunparse(("https", hostname, path, "", query, ""))


def burst_merge_key(url: str, title: str | None) -> str:
    """Return the semantic merge key used for burst grouping.

    Single-page apps such as Discord, Slack, and Notion encode their current
    state (channel, thread, message id, …) in the URL **path** rather than in
    query parameters, so two visits to "the same page" frequently differ in
    path. To keep burst-merging working across these surfaces the key uses
    only the hostname plus the normalized title, which already captures the
    user-visible page identity. Search-result and other pages whose title
    rarely changes are still distinguished by ``normalize_title``.
    """

    hostname = normalize_domain(url)
    if not hostname:
        return ""
    normalized_title = normalize_title(title)
    if not normalized_title:
        return ""
    return f"{hostname}|{normalized_title.lower()}"


def site_node_id(domain: str) -> str:
    """Build the canonical site node id for L2."""

    return f"site:{domain}"


def is_noise_visit(item: dict[str, Any]) -> bool:
    """Return whether a visit looks like a navigation-only or noise page."""

    title = str(item.get("title") or "").strip().lower()
    url = str(item.get("url") or "")
    parsed = urlparse(url)
    path = parsed.path.strip("/").lower()
    if not title:
        return True
    if any(token in title for token in NOISE_TITLE_TOKENS):
        return True
    return any(token in path for token in NOISE_PATH_TOKENS)


def should_mark_viewed(item: dict[str, Any]) -> bool:
    """Return whether a visit is strong enough to emit a VIEWED relation."""

    url = str(item.get("canonical_url") or item.get("url") or "")
    title = normalize_title(str(item.get("title") or ""))
    visit_count = max(
        int(item.get("visit_count") or 0),
        int(item.get("merged_visit_count") or 0),
    )
    parsed = urlparse(url)
    path = parsed.path.strip("/")
    if is_noise_visit(item):
        return False
    if title and path:
        return True
    return visit_count >= 3 and bool(title)


def build_source_facets(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Build exact source facets for structured browser recall."""
    url = str(item.get("canonical_url") or item.get("url") or "").strip()
    domain = str(item.get("domain") or normalize_domain(url)).strip().lower()
    title = normalize_title(str(item.get("title") or ""))
    visit_count = max(1, int(item.get("merged_visit_count") or item.get("visit_count") or 1))

    facets: list[dict[str, Any]] = []
    if domain:
        facets.append({"name": "browser.domain", "text": domain})
    if title:
        facets.append({"name": "browser.title", "text": title})
    if url:
        facets.append({"name": "browser.url", "text": url})
    facets.append({"name": "browser.visit_count", "numeric": visit_count})
    return facets


def _viewed_site_payload(item: dict[str, Any]) -> tuple[str, float, dict[str, Any]] | None:
    domain = site_domain(item)
    if not domain:
        return None
    if not should_mark_viewed(item):
        return None
    observed_at = float(item.get("visit_time") or 0.0)
    attributes = {
        "domain": domain,
        "label": domain,
        "source_kind": "site",
    }
    return domain, observed_at, attributes


def build_fact_hints(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate source-owned L2 graph hints for a history item."""

    payload = _viewed_site_payload(item)
    if payload is None:
        return []
    domain, observed_at, attributes = payload
    return [
        {
            "subject_ref": "user:self",
            "subject_type": "user",
            "predicate": "VIEWED",
            "object_ref": site_node_id(domain),
            "object_type": "software",
            "fact_kind": "interaction_evidence",
            "origin_mode": "source_structured",
            "confidence": 0.78,
            "observed_at": observed_at,
            "attributes": attributes,
        }
    ]


def build_relation_candidates(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate legacy relation candidates for a history item."""

    payload = _viewed_site_payload(item)
    if payload is None:
        return []
    domain, observed_at, object_attributes = payload
    object_id = site_node_id(domain)
    return [
        {
            "subject_id": "user:self",
            "subject_type": "user",
            "predicate": "VIEWED",
            "object_id": object_id,
            "object_type": "software",
            "confidence": 0.78,
            "observed_at": observed_at,
            "object_attributes": object_attributes,
        }
    ]


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

KNOWN_PLATFORM_DOMAINS: dict[str, str] = {
    "fandom.com": "Fandom",
    "github.com": "GitHub",
    "youtube.com": "YouTube",
    "bilibili.com": "Bilibili",
    "douyin.com": "Douyin",
    "zhihu.com": "Zhihu",
    "weibo.com": "Weibo",
    "x.com": "X",
    "twitter.com": "Twitter",
    "reddit.com": "Reddit",
    "medium.com": "Medium",
    "stackoverflow.com": "Stack Overflow",
    "wikipedia.org": "Wikipedia",
    "wiki.gg": "Wiki.gg",
    "google.com": "Google",
    "last.fm": "Last.fm",
    "spotify.com": "Spotify",
    "netflix.com": "Netflix",
    "twitch.tv": "Twitch",
    "taobao.com": "Taobao",
    "jd.com": "JD",
    "xiaohongshu.com": "Xiaohongshu",
}

def site_domain(item: dict[str, Any]) -> str:
    """Identify the visited web host without trusting page text or a conflicting domain."""
    url = str(item.get("url") or item.get("canonical_url") or "").strip()
    if url:
        if not url.lower().startswith(("https://", "http://")):
            return ""
        host = normalize_domain(url)
    else:
        host = str(item.get("domain") or "").strip().lower().removeprefix("www.")
    try:
        domain = host.removesuffix(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    labels = domain.split(".")
    if not url and len(labels) < 2:
        return ""
    if len(domain) > 253 or labels[-1].isdigit():
        return ""
    if not all(_DNS_LABEL.fullmatch(label) for label in labels):
        return ""
    return domain


def site_entity_hints(domain: str) -> list[dict[str, str]]:
    """Describe the visit's site using the same identity as its VIEWED edge."""
    if not domain:
        return []
    label = next(
        (name for host, name in KNOWN_PLATFORM_DOMAINS.items()
         if domain == host or domain.endswith(f".{host}")),
        domain,
    )
    site_id = site_node_id(domain)
    return [
        {
            "mention_text": label,
            "canonical_name_hint": domain,
            "entity_type": "software",
            "source_entity_key": site_id,
            "resolved_entity_id": site_id,
        }
    ]


def should_merge_visit(
    current: dict[str, Any],
    candidate: dict[str, Any],
    *,
    burst_window_seconds: float = BURST_WINDOW_SECONDS,
) -> bool:
    """Return whether two visits should collapse into one timeline item."""

    current_key = str(
        current.get("burst_merge_key")
        or burst_merge_key(str(current.get("url") or ""), current.get("title"))
    )
    candidate_key = str(
        candidate.get("burst_merge_key")
        or burst_merge_key(str(candidate.get("url") or ""), candidate.get("title"))
    )
    if not current_key or current_key != candidate_key:
        return False
    current_domain = str(current.get("domain") or "")
    candidate_domain = str(candidate.get("domain") or "")
    if current_domain != candidate_domain:
        return False
    current_time = float(current.get("visit_time") or 0.0)
    candidate_time = float(candidate.get("visit_time") or 0.0)
    if candidate_time - current_time > burst_window_seconds:
        return False
    current_title = normalize_title(current.get("title"))
    candidate_title = normalize_title(candidate.get("title"))
    if current_title and candidate_title and current_title != candidate_title:
        return False
    return True
