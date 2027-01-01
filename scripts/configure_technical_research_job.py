#!/usr/bin/env python3
"""Install/update the Mio-Taskhub technical research ratchet scheduled job."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

JOB_NAME = "Mio-Taskhub 技术突破研究棘轮"
PROMPT_PATH = Path(__file__).resolve().parents[1] / "docs" / "technical_research_ratchet_task.md"
DEFAULT_BASE_URL = "http://127.0.0.1:48620"
DEFAULT_CRON = "0 8 * * *"


def load_prompt(path: Path = PROMPT_PATH) -> str:
    prompt = path.read_text(encoding="utf-8").strip()
    if not prompt:
        raise ValueError(f"research prompt is empty: {path}")
    return prompt


def build_payload(prompt: str, cron_expr: str) -> dict[str, Any]:
    return {
        "name": JOB_NAME,
        "cron_expr": cron_expr,
        "action_type": "create_task",
        "enabled": True,
        "max_retries": 2,
        "timeout_seconds": 30,
        "action_config": {
            "title": "[技术研究] Mio-Taskhub 技术突破研究",
            "description": prompt,
            "stage": "ready",
            "priority": 0,
            "project": "mio-taskhub",
            "labels": ["research", "technical-ratchet", "read-only"],
            "max_retries": 2,
            "max_pending_tasks": 1,
        },
    }


def request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> Any:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Taskhub API HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach Taskhub API: {exc.reason}") from None


def configure_job(
    base_url: str,
    payload: dict[str, Any],
    token: str | None = None,
    *,
    dry_run: bool = False,
) -> str:
    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return "dry-run"

    jobs = request_json(base_url, "/api/v1/scheduled-jobs", token=token)
    if not isinstance(jobs, list):
        raise RuntimeError("unexpected response from scheduled-jobs list endpoint")
    matches = [job for job in jobs if job.get("name") == JOB_NAME]
    if len(matches) > 1:
        raise RuntimeError(
            f"found {len(matches)} jobs named {JOB_NAME!r}; refusing ambiguous update"
        )

    if matches:
        job_id = matches[0].get("id")
        if not job_id:
            raise RuntimeError("existing scheduled job has no id; refusing update")
        update = {
            key: payload[key]
            for key in ("cron_expr", "action_config", "enabled", "max_retries", "timeout_seconds")
        }
        request_json(
            base_url,
            f"/api/v1/scheduled-jobs/{job_id}",
            method="PATCH",
            token=token,
            body=update,
        )
        return f"updated:{job_id}"

    created = request_json(
        base_url,
        "/api/v1/scheduled-jobs",
        method="POST",
        token=token,
        body=payload,
    )
    job_id = created.get("id") if isinstance(created, dict) else None
    if not job_id:
        raise RuntimeError("Taskhub did not return the created scheduled job id")
    return f"created:{job_id}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("MIO_TASKHUB_URL", DEFAULT_BASE_URL))
    parser.add_argument("--cron", default=DEFAULT_CRON, help="5-field cron in Taskhub server local time")
    parser.add_argument("--token", default=os.environ.get("MIO_TASKHUB_TOKEN"))
    parser.add_argument("--prompt", type=Path, default=PROMPT_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        prompt = load_prompt(args.prompt)
        payload = build_payload(prompt, args.cron)
        result = configure_job(args.base_url, payload, args.token, dry_run=args.dry_run)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Technical research ratchet job: {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
