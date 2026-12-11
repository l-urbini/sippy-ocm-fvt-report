#!/usr/bin/env python3
"""Daily Sippy ocm-fvt reporter for rosa-stage.

Default: write a markdown table report locally and publish a secret GitHub gist.
Slack posting is disabled until a webhook is approved (--slack to enable later).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SIPPY_BASE = "https://sippy.dptools.openshift.org"
GCS_BUCKET = "test-platform-results-public"
RELEASE = "rosa-stage"
JOB_CONTAINS = "ocm-fvt"
PAGE_SIZE = 100
SUCCESS_RESULTS = {"S", "SUCCESS", "success", "Passed", "passed"}
# Prow build IDs are Twitter-style snowflakes; Sippy timestamps are second-truncated.
SNOWFLAKE_EPOCH_MS = 1288834974657
# Sippy synthetic wrappers — not useful as failure reasons for ocm-fvt jobs.
NOISE_TEST_NAMES = {
    "[sig-sippy] infrastructure should work",
    "[sig-sippy] openshift-tests should work",
    "Run multi-stage step rosa-e2e-ocm-fvt",
    "Run multi-stage test test phase",
}
# Map CLI aliases → job-name substring used in cms-ocp*.yml / Prow periodics.
# e.g. cs-rosa-hcp-ad-ocp423-latest-rc-staging-main
OCP_VERSION_ALIASES: dict[str, str] = {
    "ocp423": "ocp423",
    "4.23": "ocp423",
    "423": "ocp423",
    "ocp51": "ocp51",
    "5.1": "ocp51",
    "51": "ocp51",
    "ocp5": "ocp5",
    "ocp50": "ocp5",
    "5.0": "ocp5",
    "50": "ocp5",
}

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_REPORT_PATH = SCRIPT_DIR / "latest-report.md"


def normalize_ocp_version(raw: str | None) -> str | None:
    """Return the job-name token (ocp423 / ocp51 / ocp5) or None if unset."""
    if raw is None:
        return None
    key = raw.strip().lower()
    if not key:
        return None
    if key in OCP_VERSION_ALIASES:
        return OCP_VERSION_ALIASES[key]
    # Accept already-canonical tokens and unknown future tags as-is when they
    # look like ocpNNN / ocpN (so new matrices work without a code change).
    if key.startswith("ocp") and key[3:].replace(".", "").isalnum():
        return key.replace(".", "")
    known = ", ".join(sorted(set(OCP_VERSION_ALIASES.values())))
    raise argparse.ArgumentTypeError(
        f"unknown OCP version {raw!r}; expected one of: {known} "
        f"(or dotted aliases like 4.23 / 5.1)"
    )


def filter_description(ocp_version: str | None) -> str:
    parts = [f"job contains `{JOB_CONTAINS}`", "exclude `never-stable`"]
    if ocp_version:
        parts.insert(1, f"job contains `{ocp_version}`")
    return ", ".join(parts)


def utc_day_window(now: datetime | None = None) -> tuple[str, str, str]:
    """Return (day_label, start_iso, end_iso) for the current UTC calendar day."""
    now = now or datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (
        start.strftime("%Y-%m-%d"),
        start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def build_filter(
    day_start: str, day_end: str, ocp_version: str | None = None
) -> dict[str, Any]:
    items: list[dict[str, Any]] = [
        {
            "field": "variants",
            "operator": "has entry",
            "value": "never-stable",
            "not": True,
        },
        {"field": "job", "operator": "contains", "value": JOB_CONTAINS},
    ]
    if ocp_version:
        # Version matrices encode the pin in the job name
        # (…-ocp423-latest-rc-… / …-ocp51-latest-rc-… / …-ocp5-…).
        items.append(
            {"field": "job", "operator": "contains", "value": ocp_version}
        )
    items.extend(
        [
            {"field": "timestamp", "operator": ">=", "value": day_start},
            {"field": "timestamp", "operator": "<", "value": day_end},
        ]
    )
    return {"items": items, "logicOperator": "and"}


def fetch_runs(
    day_start: str, day_end: str, ocp_version: str | None = None
) -> list[dict[str, Any]]:
    filt = urllib.parse.quote(
        json.dumps(
            build_filter(day_start, day_end, ocp_version), separators=(",", ":")
        ),
        safe="",
    )
    rows: list[dict[str, Any]] = []
    page = 0
    total: int | None = None
    while True:
        url = (
            f"{SIPPY_BASE}/api/jobs/runs?release={RELEASE}"
            f"&filter={filt}&limit={PAGE_SIZE}&page={page}"
            f"&sortField=timestamp&sort=desc"
        )
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.load(resp)
        total = payload.get("total_rows")
        batch = payload.get("rows") or []
        rows.extend(batch)
        if not batch or (total is not None and len(rows) >= total):
            break
        page += 1
    return rows


def fetch_run_summary(prow_job_run_id: str | int) -> dict[str, Any] | None:
    """Per-run summary with testCount / testFailureCount."""
    url = (
        f"{SIPPY_BASE}/api/job/run/summary"
        f"?prow_job_run_id={urllib.parse.quote(str(prow_job_run_id))}"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        print(
            f"WARNING: summary fetch failed for {prow_job_run_id}: "
            f"HTTP {exc.code}",
            file=sys.stderr,
        )
        return None
    except OSError as exc:
        print(
            f"WARNING: summary fetch failed for {prow_job_run_id}: {exc}",
            file=sys.stderr,
        )
        return None


def _artifact_step_dir(job: str) -> str | None:
    """ci-operator artifact dir for ocm-fvt periodics (ocm-fvt-periodic-<profile>)."""
    marker = "ocm-fvt-periodic-"
    if marker not in job:
        return None
    return marker + job.split(marker, 1)[1]


def junit_report_object_path(job: str, prow_id: str | int) -> str | None:
    step_dir = _artifact_step_dir(job)
    if not step_dir:
        return None
    return (
        f"logs/{job}/{prow_id}/artifacts/{step_dir}/"
        f"rosa-e2e-ocm-fvt/artifacts/junit-ocm-fvt-report.xml"
    )


def fetch_junit_report(
    job: str, prow_id: str | int
) -> dict[str, Any] | None:
    """Parse FVT junit-ocm-fvt-report.xml: pass/fail totals + failed case details.

    These match ocmtest's `TESTING FAIL! -- N Passed | M Failed` summary, not
    Sippy/Prow's inflated suite counts (which include sig-sippy wrappers).
    """
    object_path = junit_report_object_path(job, prow_id)
    if not object_path:
        return None
    url = (
        f"https://storage.googleapis.com/{GCS_BUCKET}/"
        f"{urllib.parse.quote(object_path, safe='/')}"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/xml"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(
                f"WARNING: junit fetch failed for {prow_id}: HTTP {exc.code}",
                file=sys.stderr,
            )
        return None
    except OSError as exc:
        print(f"WARNING: junit fetch failed for {prow_id}: {exc}", file=sys.stderr)
        return None

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        print(f"WARNING: junit parse failed for {prow_id}: {exc}", file=sys.stderr)
        return None

    passed = failed = skipped = 0
    failures: list[dict[str, str]] = []
    for tc in root.iter("testcase"):
        name = (tc.get("name") or "").strip()
        if not name or _is_noise_test_name(name):
            continue
        if tc.find("skipped") is not None:
            skipped += 1
            continue
        node = tc.find("failure")
        if node is None:
            node = tc.find("error")
        if node is None:
            passed += 1
            continue
        failed += 1
        msg = (node.get("message") or "").strip()
        text = (node.text or "").strip()
        detail = msg or text
        for line in detail.splitlines():
            line = line.strip()
            if line:
                detail = line
                break
        failures.append({"name": name, "detail": detail[:240]})

    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "total": passed + failed + skipped,
        "failures": failures,
    }


def _is_noise_test_name(name: str) -> bool:
    return name in NOISE_TEST_NAMES or name.startswith("[sig-sippy]")


def enrich_failed_runs(runs: list[dict[str, Any]]) -> None:
    """Attach real FVT junit counts/failures (prefer over Sippy wrappers)."""
    failed = [r for r in runs if not is_success(r)]
    print(
        f"Enriching {len(failed)} failed run(s) with FVT junit + Sippy summary…",
        file=sys.stderr,
    )
    for run in failed:
        prow_id = run.get("prow_id") or run.get("id")
        if prow_id is None:
            continue
        summary = fetch_run_summary(prow_id)
        if summary:
            # Keep Sippy totals only as fallback when junit is missing.
            test_count = summary.get("testCount")
            fail_count = summary.get("testFailureCount")
            if isinstance(test_count, int) and isinstance(fail_count, int):
                run["summary_test_count"] = test_count
                run["summary_test_failures"] = fail_count
                run["summary_tests_passed"] = max(test_count - fail_count, 0)
            if summary.get("reason"):
                run["summary_reason"] = summary["reason"]
            sippy_named = [
                n
                for n in (summary.get("testFailures") or {})
                if isinstance(n, str) and not _is_noise_test_name(n)
            ]
            if sippy_named:
                run["sippy_named_failures"] = sippy_named

        job = run.get("job") or run.get("brief_name") or ""
        junit = fetch_junit_report(job, prow_id)
        if not junit:
            continue
        run["fvt_tests_passed"] = junit["passed"]
        run["fvt_test_failures"] = junit["failed"]
        run["fvt_tests_total"] = junit["total"]
        if junit["failures"]:
            run["fvt_failed_tests"] = junit["failures"]


def test_pass_fail_counts(run: dict[str, Any]) -> tuple[int | None, int | None]:
    """Return (passed, failed) — prefer FVT junit over Sippy prow suite counts."""
    fvt_passed = run.get("fvt_tests_passed")
    fvt_failed = run.get("fvt_test_failures")
    if isinstance(fvt_passed, int) and isinstance(fvt_failed, int):
        return fvt_passed, fvt_failed

    passed = run.get("summary_tests_passed")
    failed = run.get("summary_test_failures")
    if isinstance(passed, int) and isinstance(failed, int):
        return passed, failed
    list_failed = run.get("test_failures")
    if isinstance(list_failed, int):
        return None, list_failed
    names = [
        n for n in (run.get("failed_test_names") or []) if not _is_noise_test_name(n)
    ]
    if names:
        return None, len(names)
    return None, None


def format_pass_fail_cell(run: dict[str, Any]) -> str:
    passed, failed = test_pass_fail_counts(run)
    if passed is not None and failed is not None:
        total = run.get("fvt_tests_total")
        if not isinstance(total, int):
            total = passed + failed
        return f"{passed} passed / {failed} failed (of {total})"
    if failed is not None:
        return f"? passed / {failed} failed"
    return "n/a"


def is_success(run: dict[str, Any]) -> bool:
    result = run.get("overall_result")
    if result in SUCCESS_RESULTS:
        return True
    if run.get("succeeded") is True and not run.get("failed"):
        return True
    return False


def job_name(run: dict[str, Any]) -> str:
    return run.get("brief_name") or run.get("job") or "unknown-job"


def short_job(name: str) -> str:
    """Trim noisy prow prefix for readability."""
    marker = "ocm-fvt-periodic-"
    if marker in name:
        return name.split(marker, 1)[1]
    if name.startswith("periodic-ci-openshift-online-rosa-e2e-main-"):
        return name[len("periodic-ci-openshift-online-rosa-e2e-main-") :]
    return name


def _prow_snowflake_ms(run: dict[str, Any]) -> int | None:
    raw = run.get("prow_id") or run.get("id")
    if raw is None:
        return None
    try:
        return (int(raw) >> 22) + SNOWFLAKE_EPOCH_MS
    except (TypeError, ValueError):
        return None


def format_run_timestamp(run: dict[str, Any]) -> str:
    """Sippy wall time (UTC) to the second + ms from prow id for uniqueness.

    Sippy only stores second precision, so concurrent jobs share the same
    timestamp. Sub-second digits come from the prow snowflake id.
    """
    raw = (run.get("timestamp") or "").strip()
    base: datetime | None = None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            base = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue
    if base is None:
        base = datetime.now(timezone.utc)

    snow_ms = _prow_snowflake_ms(run)
    if snow_ms is not None:
        ms = int(snow_ms % 1000)
    elif base.microsecond:
        ms = base.microsecond // 1000
    else:
        ms = 0
    return base.strftime("%Y-%m-%d %H:%M:%S") + f".{ms:03d}Z"


def run_sort_key(run: dict[str, Any]) -> tuple[str, int]:
    """Stable sort: Sippy timestamp, then prow snowflake ms."""
    return (run.get("timestamp") or "", _prow_snowflake_ms(run) or 0)


def _short_test_name(name: str, limit: int = 120) -> str:
    """Keep Ginkgo titles readable in markdown tables."""
    name = " ".join(name.split())
    # Drop leading [It] noise if present.
    if name.startswith("[It] "):
        name = name[5:]
    if len(name) <= limit:
        return name
    return name[: limit - 1] + "…"


def failure_reason(run: dict[str, Any]) -> str:
    """Prefer real FVT junit failures over Sippy wrapper names."""
    fvt = run.get("fvt_failed_tests") or []
    if fvt:
        bits: list[str] = []
        for item in fvt[:6]:
            label = _short_test_name(item.get("name") or "unknown")
            detail = (item.get("detail") or "").strip()
            if detail and detail not in label:
                # Keep detail very short in the table cell.
                detail = " ".join(detail.split())
                if len(detail) > 80:
                    detail = detail[:79] + "…"
                bits.append(f"{label} — {detail}")
            else:
                bits.append(label)
        extra = f" (+{len(fvt) - 6} more)" if len(fvt) > 6 else ""
        return "; ".join(bits) + extra

    named = run.get("sippy_named_failures") or []
    if named:
        return ", ".join(_short_test_name(n) for n in named[:8])

    names = [
        n
        for n in (run.get("failed_test_names") or [])
        if isinstance(n, str) and not _is_noise_test_name(n)
    ]
    flags = []
    if run.get("infrastructure_failure"):
        flags.append("infrastructure_failure")
    if run.get("known_failure"):
        flags.append("known_failure")
    parts: list[str] = []
    if names:
        parts.append(", ".join(_short_test_name(str(n)) for n in names[:8]))
        if len(names) > 8:
            parts.append(f"(+{len(names) - 8} more)")
    if flags:
        parts.append("flags: " + ", ".join(flags))
    if parts:
        return " | ".join(parts)
    if run.get("summary_reason"):
        return str(run["summary_reason"])
    count = run.get("test_failures")
    if count:
        return f"{count} test failure(s) (names not in Sippy/junit)"
    return "no useful failure detail from Sippy/junit"


def format_slack_message(
    day: str, runs: list[dict[str, Any]], ocp_version: str | None = None
) -> str:
    """Compact Slack mrkdwn (kept for later when webhook is ready)."""
    passed = [r for r in runs if is_success(r)]
    failed = [r for r in runs if not is_success(r)]
    total = len(runs)
    pct = (100.0 * len(passed) / total) if total else 0.0
    ver = f", `{ocp_version}`" if ocp_version else ""

    lines = [
        f"*Sippy ocm-fvt daily report* (`{RELEASE}`{ver}, UTC `{day}`)",
        f"Filter: {filter_description(ocp_version)}",
        f"*Pass rate:* {pct:.1f}% ({len(passed)}/{total})",
        "",
    ]

    if not runs:
        lines.append("_No matching runs yet today._")
        return "\n".join(lines)

    if failed:
        lines.append(f"*Failed ({len(failed)}):*")
        for run in sorted(failed, key=run_sort_key):
            ts = format_run_timestamp(run)
            name = short_job(job_name(run))
            url = run.get("url") or ""
            reason = failure_reason(run)
            counts = format_pass_fail_cell(run)
            title = f"<{url}|{name}>" if url else name
            lines.append(f"• `{ts}` {title}")
            lines.append(
                f"    result=`{run.get('overall_result')}` tests=`{counts}` — {reason}"
            )
        lines.append("")

    if passed:
        names = sorted({short_job(job_name(r)) for r in passed})
        preview = ", ".join(f"`{n}`" for n in names[:20])
        extra = f" (+{len(names) - 20} more)" if len(names) > 20 else ""
        lines.append(f"*Passed ({len(passed)}):* {preview}{extra}")

    return "\n".join(lines)


def format_markdown_report(
    day: str,
    day_start: str,
    day_end: str,
    runs: list[dict[str, Any]],
    ocp_version: str | None = None,
) -> str:
    passed = [r for r in runs if is_success(r)]
    failed = [r for r in runs if not is_success(r)]
    total = len(runs)
    pct = (100.0 * len(passed) / total) if total else 0.0
    title = "Sippy ocm-fvt daily report"
    if ocp_version:
        title = f"{title} ({ocp_version})"

    lines = [
        f"# {title}",
        "",
        "| | |",
        "|---|---|",
        f"| **Release** | `{RELEASE}` |",
        f"| **OCP version** | `{ocp_version or 'all'}` |",
        f"| **UTC day** | `{day}` (`{day_start}` → `{day_end}`) |",
        f"| **Filter** | {filter_description(ocp_version)} |",
        f"| **Pass rate** | **{pct:.1f}%** ({len(passed)}/{total}) |",
        f"| **Failed** | {len(failed)} |",
        f"| **Passed** | {len(passed)} |",
        "",
        "_Times are UTC. Sippy stores second precision; `.mmm` comes from the "
        "prow build id so concurrent jobs stay unique._",
        "",
        f"## Failed runs ({len(failed)})",
        "",
    ]
    if not failed:
        lines.append("_None._")
    else:
        lines.extend(
            [
                "| Time (UTC) | Job | Result | FVT tests (passed / failed) | Failed FVT cases | Prow |",
                "|---|---|---|---|---|---|",
            ]
        )
        for run in sorted(failed, key=run_sort_key):
            ts = format_run_timestamp(run)
            name = short_job(job_name(run))
            res = run.get("overall_result") or "?"
            counts = format_pass_fail_cell(run)
            reason = failure_reason(run).replace("|", "\\|")
            url = run.get("url") or ""
            link = f"[log]({url})" if url else ""
            lines.append(
                f"| `{ts}` | `{name}` | `{res}` | {counts} | {reason} | {link} |"
            )

    lines.extend(["", f"## Passed runs ({len(passed)})", ""])
    if not passed:
        lines.append("_None._")
    else:
        lines.extend(
            [
                "| Time (UTC) | Job | Result | Prow |",
                "|---|---|---|---|",
            ]
        )
        for run in sorted(passed, key=run_sort_key):
            ts = format_run_timestamp(run)
            name = short_job(job_name(run))
            res = run.get("overall_result") or "S"
            url = run.get("url") or ""
            link = f"[log]({url})" if url else ""
            lines.append(f"| `{ts}` | `{name}` | `{res}` | {link} |")

    return "\n".join(lines) + "\n"


def write_report_file(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    print(f"Wrote {path}", file=sys.stderr)


def publish_gist(
    markdown: str, day: str, ocp_version: str | None = None
) -> str:
    """Create a secret GitHub gist via `gh`. Returns the gist URL."""
    ver_tag = f"-{ocp_version}" if ocp_version else ""
    ver_desc = f" {ocp_version}" if ocp_version else ""
    with tempfile.TemporaryDirectory(prefix="sippy-ocm-fvt-") as tmp:
        filename = f"sippy-ocm-fvt{ver_tag}-{day}.md"
        path = Path(tmp) / filename
        path.write_text(markdown, encoding="utf-8")
        proc = subprocess.run(
            [
                "gh",
                "gist",
                "create",
                str(path),
                "--desc",
                f"Sippy ocm-fvt daily report rosa-stage{ver_desc} {day} UTC",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gh gist create failed (exit {proc.returncode}): {detail}")
    # gh prints progress on stderr and URL on stdout
    url = (proc.stdout or "").strip().splitlines()[-1].strip()
    if not url.startswith("http"):
        raise RuntimeError(f"gh gist create did not return a URL: {proc.stdout!r}")
    return url


def post_slack(webhook_url: str, text: str) -> None:
    body = json.dumps({"text": text}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 300:
                raise RuntimeError(f"Slack webhook HTTP {resp.status}: {raw}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Slack webhook HTTP {exc.code}: {detail}") from exc


def default_report_path(ocp_version: str | None) -> Path:
    if ocp_version:
        return SCRIPT_DIR / f"latest-report-{ocp_version}.md"
    return DEFAULT_REPORT_PATH


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Report today's UTC Sippy ocm-fvt rosa-stage runs as markdown tables; "
            "publish a secret GitHub gist. Slack is off by default."
        )
    )
    parser.add_argument(
        "--ocp-version",
        "-v",
        type=normalize_ocp_version,
        default=None,
        metavar="TOKEN",
        help=(
            "Limit to a version matrix by job-name token: ocp423, ocp51, ocp5 "
            "(aliases: 4.23, 5.1, 5.0). Omit for all ocm-fvt jobs."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print markdown to stdout and write local file; skip gist and Slack",
    )
    parser.add_argument(
        "--no-gist",
        action="store_true",
        help="Do not create a GitHub gist",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Local markdown path (default: latest-report.md, or "
            "latest-report-<ocp-version>.md when -v is set)"
        ),
    )
    parser.add_argument(
        "--slack",
        action="store_true",
        default=False,
        help="Also post compact Slack mrkdwn via webhook (disabled by default)",
    )
    parser.add_argument(
        "--webhook-url",
        default=os.environ.get("SLACK_WEBHOOK_URL", ""),
        help="Slack incoming webhook URL (default: $SLACK_WEBHOOK_URL)",
    )
    args = parser.parse_args(argv)
    ocp_version: str | None = args.ocp_version

    day, day_start, day_end = utc_day_window()
    ver_note = f" ocp={ocp_version}" if ocp_version else ""
    print(
        f"Fetching Sippy runs for {RELEASE}{ver_note} {day} UTC "
        f"[{day_start} .. {day_end})",
        file=sys.stderr,
    )
    runs = fetch_runs(day_start, day_end, ocp_version)
    print(f"Got {len(runs)} run(s)", file=sys.stderr)
    enrich_failed_runs(runs)

    markdown = format_markdown_report(
        day, day_start, day_end, runs, ocp_version
    )
    out_path = Path(
        args.output if args.output is not None else default_report_path(ocp_version)
    ).expanduser()
    write_report_file(out_path, markdown)

    if args.dry_run:
        print(markdown)
        print("Dry-run: skipped gist and Slack", file=sys.stderr)
        return 0

    if not args.no_gist:
        try:
            gist_url = publish_gist(markdown, day, ocp_version)
        except Exception as exc:  # noqa: BLE001 — surface to cron log
            print(f"ERROR: gist publish failed: {exc}", file=sys.stderr)
            return 1
        print(f"Gist: {gist_url}", file=sys.stderr)
        print(gist_url)

    # Slack is off by default until webhook is approved / destination verified.
    if args.slack:
        if not args.webhook_url:
            print(
                "ERROR: --slack requires SLACK_WEBHOOK_URL / --webhook-url",
                file=sys.stderr,
            )
            return 2
        post_slack(
            args.webhook_url, format_slack_message(day, runs, ocp_version)
        )
        print("Posted to Slack webhook", file=sys.stderr)
    else:
        print(
            "Slack reporting disabled (pass --slack when webhook is ready)",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
