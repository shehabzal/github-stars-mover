#!/usr/bin/env python3
"""Copy GitHub starred repositories from an old account to a new account.

Uses only the Python 3 standard library. Preserves starring order by starring
the oldest repositories first (so the newest stars stay at the top of the new
account's list) and skips repositories already starred on the new account.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "githubstars-copy-script/1.0"
NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')

logger = logging.getLogger("copy_stars")


class GitHubAPIError(RuntimeError):
    """Raised on non-recoverable GitHub API errors."""

    def __init__(self, status: int, message: str, url: str) -> None:
        super().__init__(f"GitHub API error {status} for {url}: {message}")
        self.status = status
        self.message = message
        self.url = url


@dataclass(frozen=True)
class CopySummary:
    """Outcome counters for a star copy run."""

    source_total: int
    already_starred: int
    planned: int
    starred: int
    skipped_missing: int
    failed: int


# ---------------------------------------------------------------------------
# Pure deterministic logic
# ---------------------------------------------------------------------------


def parse_next_link(link_header: str | None) -> str | None:
    """Extract the `rel="next"` URL from a GitHub Link header, if present."""
    if not link_header:
        return None
    match = NEXT_LINK_RE.search(link_header)
    return match.group(1) if match else None


def plan_stars_to_copy(
    source_repos_newest_first: Iterable[str],
    existing_target_repos: Iterable[str],
) -> list[str]:
    """Return repos to star, oldest first, excluding already-starred repos.

    GitHub's /starred endpoints return most recently starred repos first.
    Reversing the list ensures older stars get earlier timestamps on the new
    account so the final newest-first view matches the old account's order.
    """
    existing_lower = {repo.lower() for repo in existing_target_repos}
    seen_lower: set[str] = set()
    deduped_newest_first: list[str] = []

    for repo in source_repos_newest_first:
        key = repo.lower()
        if key in existing_lower or key in seen_lower:
            continue
        seen_lower.add(key)
        deduped_newest_first.append(repo)

    deduped_newest_first.reverse()
    return deduped_newest_first


def compute_retry_delay(
    status: int,
    headers: Mapping[str, str],
    body_text: str,
    attempt: int,
    now: float,
) -> float | None:
    """Compute seconds to wait before retrying a rate-limited or 5xx response.

    Returns None when the error is not retryable.
    """
    lower_headers = {k.lower(): v for k, v in headers.items()}

    if status in (403, 429):
        retry_after = lower_headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(1.0, float(retry_after))
            except ValueError:
                pass

        remaining = lower_headers.get("x-ratelimit-remaining")
        reset = lower_headers.get("x-ratelimit-reset")
        if remaining == "0" and reset is not None:
            try:
                # Add a 2-second buffer to avoid hitting the boundary before reset.
                return max(1.0, float(reset) - now + 2.0)
            except ValueError:
                pass

        lower_body = body_text.lower()
        if status == 429 or "rate limit" in lower_body or "abuse detection" in lower_body:
            return float(min(120, 15 * (2**attempt)))

        return None

    if 500 <= status < 600:
        return float(min(60, 2 * (2**attempt)))

    return None


def redact_secrets(text: str, secrets: Iterable[str | None]) -> str:
    """Replace any non-empty secret values in text with <REDACTED>."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "<REDACTED>")
    return redacted


# ---------------------------------------------------------------------------
# I/O shell (GitHub REST API client)
# ---------------------------------------------------------------------------


class GitHubClient:
    """Minimal stdlib HTTP client for GitHub REST API v3."""

    def __init__(
        self,
        *,
        opener: Callable[..., Any] = urllib.request.urlopen,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.time,
        max_retries: int = 5,
        timeout: float = 30.0,
    ) -> None:
        self._opener = opener
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._max_retries = max_retries
        self._timeout = timeout

    def request(
        self,
        method: str,
        url: str,
        *,
        token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)

        for attempt in range(self._max_retries + 1):
            req = urllib.request.Request(url, method=method, headers=headers)
            try:
                with self._opener(req, timeout=self._timeout) as resp:
                    status = resp.status if hasattr(resp, "status") else resp.getcode()
                    resp_headers = dict(resp.headers.items())
                    body = resp.read()
                    logger.debug(
                        "HTTP %s %s -> %s (remaining=%s)",
                        method,
                        url,
                        status,
                        resp_headers.get("X-RateLimit-Remaining", "?"),
                    )
                    return status, resp_headers, body
            except urllib.error.HTTPError as exc:
                status = exc.code
                resp_headers = dict(exc.headers.items()) if exc.headers else {}
                raw_body = exc.read() if exc.fp is not None else b""
                body_text = redact_secrets(
                    raw_body.decode("utf-8", errors="replace"),
                    [token],
                )

                delay = compute_retry_delay(
                    status, resp_headers, body_text, attempt, self._clock()
                )
                if delay is not None and attempt < self._max_retries:
                    logger.warning(
                        "HTTP %s %s -> %s; retrying in %.1fs (attempt %d/%d)",
                        method,
                        url,
                        status,
                        delay,
                        attempt + 1,
                        self._max_retries,
                    )
                    self._sleep(delay)
                    continue

                message = _extract_error_message(body_text) or exc.reason or "Unknown error"
                raise GitHubAPIError(status, message, url) from exc
            except urllib.error.URLError as exc:
                if attempt < self._max_retries:
                    delay = float(min(60, 2 * (2**attempt)))
                    logger.warning(
                        "Network error on %s %s (%s); retrying in %.1fs (attempt %d/%d)",
                        method,
                        url,
                        exc.reason,
                        delay,
                        attempt + 1,
                        self._max_retries,
                    )
                    self._sleep(delay)
                    continue
                raise GitHubAPIError(0, f"Network error: {exc.reason}", url) from exc

        raise GitHubAPIError(0, "Exhausted retries", url)

    def list_starred(
        self,
        *,
        username: str | None = None,
        token: str | None = None,
    ) -> list[str]:
        """Fetch all starred repo full_names (newest starred first)."""
        if username:
            encoded_user = urllib.parse.quote(username, safe="")
            url: str | None = (
                f"{API_BASE}/users/{encoded_user}/starred"
                "?per_page=100&sort=created&direction=desc"
            )
        else:
            if not token:
                raise ValueError("A token is required when listing /user/starred without a username.")
            url = f"{API_BASE}/user/starred?per_page=100&sort=created&direction=desc"

        repos: list[str] = []
        page = 0
        while url:
            page += 1
            _, headers, body = self.request("GET", url, token=token)
            items = json.loads(body.decode("utf-8"))
            if not isinstance(items, list):
                raise GitHubAPIError(200, "Unexpected non-list response from starred endpoint", url)
            for item in items:
                full_name = item.get("full_name")
                if full_name:
                    repos.append(full_name)
            logger.info("Fetched page %d (%d repos so far)", page, len(repos))
            next_header = next(
                (v for k, v in headers.items() if k.lower() == "link"),
                None,
            )
            url = parse_next_link(next_header)

        return repos

    def star_repo(self, full_name: str, *, token: str) -> bool:
        """Star a repository on the authenticated account.

        Returns True on success, False if the repo does not exist or is
        inaccessible (404). Raises GitHubAPIError on auth or other errors.
        """
        owner, repo = full_name.split("/", 1)
        url = (
            f"{API_BASE}/user/starred/"
            f"{urllib.parse.quote(owner, safe='')}/"
            f"{urllib.parse.quote(repo, safe='')}"
        )
        try:
            # GitHub requires Content-Length: 0 on PUT /user/starred/{owner}/{repo}.
            self.request(
                "PUT",
                url,
                token=token,
                extra_headers={"Content-Length": "0"},
            )
            return True
        except GitHubAPIError as exc:
            if exc.status == 404:
                return False
            raise


def _extract_error_message(body_text: str) -> str:
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            return parsed["message"]
    except json.JSONDecodeError:
        pass
    return body_text.strip()[:200]


def copy_stars(
    client: GitHubClient,
    *,
    old_user: str | None,
    old_token: str | None,
    new_token: str | None,
    dry_run: bool = False,
    delay_seconds: float = 1.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CopySummary:
    """Orchestrate fetching, planning, and starring repositories."""
    if not old_user and not old_token:
        raise ValueError("Provide --old-user or set GITHUB_OLD_TOKEN.")
    if not dry_run and not new_token:
        raise ValueError("GITHUB_NEW_TOKEN is required unless running with --dry-run.")

    # When reading public stars of --old-user, prefer old_token if provided,
    # otherwise reuse new_token to avoid the 60 req/hr unauthenticated limit.
    read_token = old_token or (new_token if old_user else None)
    if old_user:
        logger.info("Fetching public stars for old account '%s'...", old_user)
        source_repos = client.list_starred(username=old_user, token=read_token)
    else:
        logger.info("Fetching stars for authenticated old account (/user/starred)...")
        source_repos = client.list_starred(username=None, token=old_token)

    if new_token:
        logger.info("Fetching existing stars on new account...")
        existing_target = set(client.list_starred(username=None, token=new_token))
    else:
        logger.warning(
            "GITHUB_NEW_TOKEN not set in --dry-run; cannot filter already-starred repos."
        )
        existing_target = set()

    to_star = plan_stars_to_copy(source_repos, existing_target)
    already_starred_count = len(source_repos) - len(to_star)
    logger.info(
        "Found %d source stars (%d already starred or duplicate, %d to copy).",
        len(source_repos),
        already_starred_count,
        len(to_star),
    )

    if dry_run:
        for idx, repo in enumerate(to_star, start=1):
            print(f"[dry-run {idx}/{len(to_star)}] Would star {repo}")
        return CopySummary(
            source_total=len(source_repos),
            already_starred=already_starred_count,
            planned=len(to_star),
            starred=0,
            skipped_missing=0,
            failed=0,
        )

    assert new_token is not None
    starred = 0
    skipped_missing = 0
    failed = 0

    for idx, repo in enumerate(to_star, start=1):
        try:
            ok = client.star_repo(repo, token=new_token)
        except GitHubAPIError as exc:
            if exc.status in (401, 403):
                logger.error(
                    "Authentication/permission error (%s) while starring %s: %s. "
                    "Use a Classic PAT with 'public_repo' (or 'repo'), or a Fine-grained PAT "
                    "with Repository access set to 'Public repositories' (gives Metadata: read) "
                    "AND Account permissions 'Starring: Read and write'.",
                    exc.status,
                    repo,
                    exc.message,
                )
                raise
            logger.error("[%d/%d] Failed to star %s: %s", idx, len(to_star), repo, exc.message)
            failed += 1
        else:
            if ok:
                starred += 1
                logger.info("[%d/%d] Starred %s", idx, len(to_star), repo)
            else:
                skipped_missing += 1
                logger.warning(
                    "[%d/%d] Skipped %s (404: deleted or private/inaccessible)",
                    idx,
                    len(to_star),
                    repo,
                )

        if idx < len(to_star) and delay_seconds > 0:
            sleep_fn(delay_seconds)

    return CopySummary(
        source_total=len(source_repos),
        already_starred=already_starred_count,
        planned=len(to_star),
        starred=starred,
        skipped_missing=skipped_missing,
        failed=failed,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Copy GitHub starred repositories from an old account to a new account, "
            "preserving order (oldest first) and skipping already-starred repos."
        )
    )
    parser.add_argument(
        "--old-user",
        help=(
            "GitHub username of the old account (copies public stars). "
            "Omit and set GITHUB_OLD_TOKEN to copy from the authenticated old account "
            "(including private starred repos)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List repositories that would be starred without modifying the new account.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help=(
            "Seconds to wait between star requests to preserve timestamps and respect "
            "GitHub secondary rate limits (default: 1.0)."
        ),
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=5,
        help="Maximum retries on rate-limit or 5xx responses (default: 5).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.delay < 0:
        parser.error("--delay must be >= 0")
    if args.max_retries < 0:
        parser.error("--max-retries must be >= 0")

    old_token = os.environ.get("GITHUB_OLD_TOKEN") or None
    new_token = os.environ.get("GITHUB_NEW_TOKEN") or None

    if not args.old_user and not old_token:
        parser.error("Provide --old-user <username> or set GITHUB_OLD_TOKEN.")

    if not new_token and not args.dry_run:
        if sys.stdin.isatty():
            new_token = getpass.getpass("Enter GITHUB_NEW_TOKEN (input hidden): ").strip() or None
        if not new_token:
            logger.error("GITHUB_NEW_TOKEN is required. Set it in your environment and retry.")
            return 2

    client = GitHubClient(max_retries=args.max_retries)
    try:
        summary = copy_stars(
            client,
            old_user=args.old_user,
            old_token=old_token,
            new_token=new_token,
            dry_run=args.dry_run,
            delay_seconds=args.delay,
        )
    except KeyboardInterrupt:
        logger.warning("Interrupted by user. Re-run the script to resume; already-starred repos will be skipped.")
        return 130
    except (GitHubAPIError, ValueError) as exc:
        logger.error("%s", redact_secrets(str(exc), [old_token, new_token]))
        return 1

    logger.info(
        "Done. source=%d already_starred=%d planned=%d starred=%d skipped_missing=%d failed=%d",
        summary.source_total,
        summary.already_starred,
        summary.planned,
        summary.starred,
        summary.skipped_missing,
        summary.failed,
    )
    return 1 if summary.failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
