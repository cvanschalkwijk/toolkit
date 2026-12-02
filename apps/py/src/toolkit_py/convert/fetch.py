"""
URL fetchers for the convert_url tool.

Two strategies:
  - "direct"   — plain HTTP GET via requests. Cheap, fast, enough for most
                 pages. Blocked by Cloudflare challenges, aggressive WAFs,
                 and sites that fingerprint python-requests.
  - "stealth"  — POST to a FlareSolverr instance (`FLARESOLVERR_URL`) which
                 drives a headful Chromium, solves CF Turnstile / JS
                 challenges, and hands back the post-challenge HTML.

Stealth returns HTML only — if the URL points at a binary (PDF, image),
FlareSolverr renders it as a Chrome download / preview page rather than
fetching the bytes directly. For binary content use the direct path
(upstream sites rarely block raw byte fetches) or pre-download and use
convert_file instead.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

import requests

FetcherChoice = Literal["direct", "stealth"]

# Matches a recent Chrome on Linux — plenty of sites reject the default
# `python-requests/2.x` UA outright. The stealth path overrides this with
# whatever UA FlareSolverr's Chromium actually used.
_DIRECT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)

_DEFAULT_TIMEOUT_S = 60.0

# Stealth solve budget (FlareSolverr `maxTimeout`). 45s, not the 60s direct default
# (toolkit#10): measured over ~43h of production stealth traffic (3,571 successful solves,
# 2026-11-30..12-02) p50 13.3s, p90 32.4s, p95 44.0s, p99 60.7s; every one of 1,156
# failures ran to the timeout. A FlareSolverr replica has only 4 threads, so a challenge
# that will never solve holds one for the whole budget. 45s sits just above p95 and frees
# that thread 15s sooner. Override with FLARESOLVERR_MAX_TIMEOUT_S.
_DEFAULT_STEALTH_TIMEOUT_S = 45.0


@dataclass(frozen=True)
class FetchResult:
    content: bytes
    final_url: str
    status_code: int
    content_type: str
    fetcher_used: FetcherChoice


class FetchError(Exception):
    """Raised when a fetch fails in a way the caller should surface."""


class StealthTimeout(FetchError):
    """FlareSolverr ran out its solve budget (challenge never cleared or page never loaded).

    Distinct from other fetch errors so callers can count timeouts per domain and back off a
    domain whose challenges are not solving, instead of tying up FlareSolverr threads.
    """


def stealth_timeout_s() -> float:
    raw = (os.environ.get("FLARESOLVERR_MAX_TIMEOUT_S") or "").strip()
    if not raw:
        return _DEFAULT_STEALTH_TIMEOUT_S
    try:
        val = float(raw)
    except ValueError:
        return _DEFAULT_STEALTH_TIMEOUT_S
    return val if val > 0 else _DEFAULT_STEALTH_TIMEOUT_S


def _flaresolverr_url() -> str | None:
    val = (os.environ.get("FLARESOLVERR_URL") or "").strip()
    return val or None


def fetch_html(
    url: str,
    fetcher: FetcherChoice = "direct",
    *,
    timeout_s: float | None = None,
) -> FetchResult:
    """`timeout_s=None` means the fetcher's default: 60s direct, stealth_timeout_s() stealth."""
    if fetcher == "direct":
        return _fetch_direct(url, _DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s)
    if fetcher == "stealth":
        base = _flaresolverr_url()
        if not base:
            raise FetchError(
                "fetcher='stealth' requires FLARESOLVERR_URL to be set "
                "(bring up `docker compose --profile stealth up -d` or "
                "point at an existing instance)"
            )
        return _fetch_via_flaresolverr(
            url, base, stealth_timeout_s() if timeout_s is None else timeout_s
        )
    raise ValueError(f"unknown fetcher: {fetcher}")


def _fetch_direct(url: str, timeout_s: float) -> FetchResult:
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": _DIRECT_UA, "Accept": "*/*"},
            timeout=timeout_s,
            allow_redirects=True,
        )
    except requests.RequestException as e:
        raise FetchError(f"direct fetch failed: {e}") from e
    if not resp.ok:
        raise FetchError(f"direct fetch returned {resp.status_code} for {url}")
    return FetchResult(
        content=resp.content,
        final_url=resp.url,
        status_code=resp.status_code,
        content_type=resp.headers.get("content-type", ""),
        fetcher_used="direct",
    )


def _fetch_via_flaresolverr(url: str, base: str, timeout_s: float) -> FetchResult:
    endpoint = base.rstrip("/") + "/v1"
    # FlareSolverr's `maxTimeout` is in milliseconds and covers the full
    # challenge-solve + page-load window. Pad ours to match.
    body = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": int(timeout_s * 1000),
    }
    try:
        resp = requests.post(
            endpoint,
            json=body,
            # Give the outer HTTP call a bit more headroom than the
            # inner solve budget so we see FlareSolverr's error JSON
            # instead of our own timeout if the challenge takes a
            # while.
            timeout=timeout_s + 10,
        )
    except requests.Timeout as e:
        raise StealthTimeout(
            f"stealth_timeout: no flaresolverr response within {timeout_s + 10:.0f}s for {url}"
        ) from e
    except requests.RequestException as e:
        raise FetchError(f"flaresolverr POST failed: {e}") from e

    # FlareSolverr reports a solve timeout as HTTP 500 with JSON
    # {"status": "error", "message": "Error: Error solving the challenge. Timeout after 45.0 seconds."}
    try:
        data = resp.json()
    except ValueError:
        data = None
    message = str((data or {}).get("message", "")) if isinstance(data, dict) else ""
    if _is_solve_timeout(message):
        raise StealthTimeout(f"stealth_timeout: {message} ({url})")
    if not resp.ok:
        raise FetchError(
            f"flaresolverr returned {resp.status_code}: {resp.text[:400]}"
        )
    if not isinstance(data, dict):
        raise FetchError(f"flaresolverr returned non-JSON body: {resp.text[:400]}")
    if data.get("status") != "ok":
        # FlareSolverr puts the reason in `message` when status != ok
        # (e.g. "Challenge detected but solver is not enabled").
        raise FetchError(
            f"flaresolverr declined: {data.get('message', 'unknown error')}"
        )

    solution = data.get("solution") or {}
    html = solution.get("response", "") or ""
    headers = solution.get("headers") or {}
    content_type = (
        headers.get("Content-Type")
        or headers.get("content-type")
        or "text/html; charset=utf-8"
    )
    return FetchResult(
        content=html.encode("utf-8"),
        final_url=solution.get("url", url),
        status_code=int(solution.get("status", 200)),
        content_type=content_type,
        fetcher_used="stealth",
    )


def _is_solve_timeout(message: str) -> bool:
    return "Timeout after" in message
