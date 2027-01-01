"""Unit tests for copy_stars.py."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from email.message import Message
from typing import Any

import copy_stars


class FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def make_http_error(
    url: str,
    status: int,
    body: str,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(
        url=url,
        code=status,
        msg="Error",
        hdrs=msg,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class PureLogicTests(unittest.TestCase):
    def test_parse_next_link(self) -> None:
        header = (
            '<https://api.github.com/users/alice/starred?page=2>; rel="next", '
            '<https://api.github.com/users/alice/starred?page=5>; rel="last"'
        )
        self.assertEqual(
            copy_stars.parse_next_link(header),
            "https://api.github.com/users/alice/starred?page=2",
        )
        self.assertIsNone(
            copy_stars.parse_next_link(
                '<https://api.github.com/users/alice/starred?page=1>; rel="prev"'
            )
        )
        self.assertIsNone(copy_stars.parse_next_link(None))

    def test_plan_stars_to_copy_preserves_oldest_first_and_skips_existing(self) -> None:
        # GitHub returns newest first: newest -> middle -> oldest
        source = ["org/newest", "Org/Middle", "org/oldest", "org/newest"]
        existing = ["org/middle"]

        planned = copy_stars.plan_stars_to_copy(source, existing)
        self.assertEqual(planned, ["org/oldest", "org/newest"])

    def test_compute_retry_delay_rate_limit_headers(self) -> None:
        self.assertEqual(
            copy_stars.compute_retry_delay(
                429, {"Retry-After": "12"}, "", attempt=0, now=1000.0
            ),
            12.0,
        )
        self.assertEqual(
            copy_stars.compute_retry_delay(
                403,
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1060"},
                "",
                attempt=0,
                now=1000.0,
            ),
            62.0,
        )
        self.assertEqual(
            copy_stars.compute_retry_delay(
                403,
                {},
                '{"message": "You have exceeded a secondary rate limit."}',
                attempt=1,
                now=1000.0,
            ),
            30.0,
        )
        # Non-rate-limit 403 (e.g. missing token scope) should not retry.
        self.assertIsNone(
            copy_stars.compute_retry_delay(
                403,
                {"X-RateLimit-Remaining": "4999"},
                '{"message": "Resource not accessible by personal access token"}',
                attempt=0,
                now=1000.0,
            )
        )
        # 5xx retries with exponential backoff.
        self.assertEqual(
            copy_stars.compute_retry_delay(503, {}, "", attempt=2, now=1000.0),
            8.0,
        )
        # 404 is not retryable.
        self.assertIsNone(copy_stars.compute_retry_delay(404, {}, "", attempt=0, now=1000.0))

    def test_redact_secrets(self) -> None:
        self.assertEqual(
            copy_stars.redact_secrets("token ghp_secret123 failed", ["ghp_secret123", None]),
            "token <REDACTED> failed",
        )


class GitHubClientAndFlowTests(unittest.TestCase):
    def test_list_starred_pagination_and_retry(self) -> None:
        calls: list[tuple[str, str, str | None]] = []
        sleeps: list[float] = []
        state = {"failed_once": False}

        def fake_opener(req: Any, timeout: float = 30.0) -> FakeResponse:
            calls.append((req.get_method(), req.full_url, req.get_header("Authorization")))
            if "page=2" in req.full_url:
                if not state["failed_once"]:
                    state["failed_once"] = True
                    raise make_http_error(
                        req.full_url,
                        429,
                        '{"message": "rate limit"}',
                        headers={"Retry-After": "3"},
                    )
                return FakeResponse(200, json.dumps([{"full_name": "old/repo1"}]).encode())

            return FakeResponse(
                200,
                json.dumps([{"full_name": "old/repo3"}, {"full_name": "old/repo2"}]).encode(),
                headers={
                    "Link": '<https://api.github.com/users/alice/starred?page=2>; rel="next"'
                },
            )

        client = copy_stars.GitHubClient(
            opener=fake_opener,
            sleep_fn=sleeps.append,
            clock_fn=lambda: 1000.0,
        )
        repos = client.list_starred(username="alice", token="tok123")
        self.assertEqual(repos, ["old/repo3", "old/repo2", "old/repo1"])
        self.assertEqual(sleeps, [3.0])
        self.assertEqual(calls[0][2], "Bearer tok123")

    def test_copy_stars_end_to_end_order_skip_and_404(self) -> None:
        put_repos: list[str] = []
        get_auth_headers: dict[str, str | None] = {}
        sleeps: list[float] = []

        def fake_opener(req: Any, timeout: float = 30.0) -> FakeResponse:
            method = req.get_method()
            url = req.full_url
            if method == "GET" and "/users/olduser/starred" in url:
                get_auth_headers["old"] = req.get_header("Authorization")
                payload = [
                    {"full_name": "a/newest"},
                    {"full_name": "a/deleted"},
                    {"full_name": "a/already"},
                    {"full_name": "a/oldest"},
                ]
                return FakeResponse(200, json.dumps(payload).encode())
            if method == "GET" and "/user/starred" in url:
                get_auth_headers["new"] = req.get_header("Authorization")
                payload = [{"full_name": "A/Already"}]
                return FakeResponse(200, json.dumps(payload).encode())
            if method == "PUT" and "/user/starred/" in url:
                repo_path = url.split("/user/starred/", 1)[1]
                put_repos.append(repo_path)
                self.assertEqual(req.get_header("Content-length"), "0")
                if repo_path == "a/deleted":
                    raise make_http_error(url, 404, '{"message": "Not Found"}')
                return FakeResponse(204, b"")
            raise AssertionError(f"Unexpected request: {method} {url}")

        client = copy_stars.GitHubClient(
            opener=fake_opener,
            sleep_fn=sleeps.append,
            clock_fn=lambda: 1000.0,
        )
        summary = copy_stars.copy_stars(
            client,
            old_user="olduser",
            old_token=None,
            new_token="new_tok",
            dry_run=False,
            delay_seconds=0.5,
            sleep_fn=sleeps.append,
        )

        # Should reuse new_token to read public stars of olduser (higher rate limit).
        self.assertEqual(get_auth_headers["old"], "Bearer new_tok")
        self.assertEqual(get_auth_headers["new"], "Bearer new_tok")
        # Starred oldest first, skipping a/already.
        self.assertEqual(put_repos, ["a/oldest", "a/deleted", "a/newest"])
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(
            summary,
            copy_stars.CopySummary(
                source_total=4,
                already_starred=1,
                planned=3,
                starred=2,
                skipped_missing=1,
                failed=0,
            ),
        )

    def test_copy_stars_dry_run_makes_no_put_requests(self) -> None:
        methods: list[str] = []

        def fake_opener(req: Any, timeout: float = 30.0) -> FakeResponse:
            methods.append(req.get_method())
            if "/users/olduser/starred" in req.full_url:
                return FakeResponse(200, json.dumps([{"full_name": "x/y"}]).encode())
            if "/user/starred" in req.full_url:
                return FakeResponse(200, json.dumps([]).encode())
            raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

        client = copy_stars.GitHubClient(opener=fake_opener)
        summary = copy_stars.copy_stars(
            client,
            old_user="olduser",
            old_token=None,
            new_token="new_tok",
            dry_run=True,
        )
        self.assertNotIn("PUT", methods)
        self.assertEqual(summary.planned, 1)
        self.assertEqual(summary.starred, 0)


if __name__ == "__main__":
    unittest.main()
