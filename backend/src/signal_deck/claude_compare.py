"""Spawn a headless Claude run for the `compare-run-pnl` skill on a rustle run.

Tracks in-flight and finished jobs in memory (keyed by `(project, run_id)` and
by `job_id`), streaming output from the configured `claude_cmd` prefix (default
`claude -p`) invoked inside `rustle_cwd` and extracting the published artifact
URL (e.g. a Claude artifact link or secret GitHub Gist URL) once the process
finishes.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .runs import _config_label, find_run, ticktrader_run_date

DEFAULT_CLAUDE_CMD = "claude -p"

# Matches standard https:// URLs in Claude's output (claude.ai artifacts,
# gist.github.com secret gists, etc.), stripping trailing markdown/punctuation.
_URL_RE = re.compile(r"https://[^\s<>()\[\]\"'`]+")
_TRAILING_PUNCT = ".,;:!?)]}'\""


@dataclass
class ClaudeCompareJob:
    job_id: str
    project: str
    run_id: str
    config_name: str
    run_date: str
    window: str
    status: str  # "running" | "succeeded" | "failed"
    started_at: float
    ended_at: float | None = None
    artifact_url: str | None = None
    urls: list[str] = field(default_factory=list)
    output: str = ""
    error: str | None = None


def extract_artifact_urls(text: str) -> list[str]:
    """Extract unique https:// URLs from Claude output, prioritizing shareable
    Claude artifact and GitHub Gist links first."""
    seen: set[str] = set()
    urls: list[str] = []
    for raw in _URL_RE.findall(text):
        cleaned = raw.rstrip(_TRAILING_PUNCT)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        urls.append(cleaned)

    def _priority(url: str) -> int:
        lower = url.lower()
        if "claude.ai" in lower and ("artifact" in lower or "share" in lower):
            return 0
        if "gist.github.com" in lower:
            return 1
        if "claude.ai" in lower or "github.com" in lower:
            return 2
        return 3

    return sorted(urls, key=_priority)


def _infer_rustle_date(run_dir: Path, manifest: dict) -> str:
    """Resolve `YYYYMMDD` for a rustle run from its folder name or `started_at`."""
    return ticktrader_run_date(run_dir, manifest)


def build_compare_prompt(
    *,
    config_name: str,
    run_date: str,
    run_dir: Path,
    run_type: str,
    window: str = "auto",
    second_run_dir: Path | None = None,
    second_label: str | None = None,
) -> str:
    """Build the prompt instructing Claude to run the `compare-run-pnl` skill
    and return a shareable (non-private / unlisted) artifact link."""
    window_clause = f" Use `--window {window}`." if window and window != "auto" else ""
    if second_run_dir is not None:
        label_b = second_label or second_run_dir.name
        return (
            f"Use the compare-run-pnl skill to compare `{run_dir}` (`{config_name}`) "
            f"against `{second_run_dir}` (`{label_b}`) on date `{run_date}`.{window_clause} "
            f"Publish a shareable (non-private / unlisted) artifact or secret GitHub Gist "
            f"and print the final shareable URL clearly on its own line."
        )
    if run_type == "live":
        return (
            f"Use the compare-run-pnl skill for live config `{config_name}` on date `{run_date}` "
            f"(live run directory: `{run_dir}`).{window_clause} "
            f"Generate the checkpoint-free throwaway backtest config, run tt-replay if needed, "
            f"compare live vs backtest, publish a shareable (non-private / unlisted) artifact "
            f"or secret GitHub Gist, and print the final shareable URL clearly on its own line."
        )
    return (
        f"Use the compare-run-pnl skill to analyze and compare rustle run `{config_name}` "
        f"at `{run_dir}` (date `{run_date}`).{window_clause} "
        f"Publish a shareable (non-private / unlisted) artifact or secret GitHub Gist "
        f"and print the final shareable URL clearly on its own line."
    )


class ClaudeCompareManager:
    def __init__(
        self,
        *,
        rustle_root: Path | None,
        rustle_cwd: Path | None,
        claude_cmd: str = DEFAULT_CLAUDE_CMD,
        log_identity: Path | None = None,
    ) -> None:
        self._rustle_root = rustle_root
        self._rustle_cwd = rustle_cwd
        self._claude_cmd = claude_cmd
        self._log_identity = log_identity
        self._lock = threading.Lock()
        self._jobs_by_run: dict[tuple[str, str], ClaudeCompareJob] = {}

    def get_latest_job(self, project: str, run_id: str) -> dict | None:
        with self._lock:
            job = self._jobs_by_run.get((project, run_id))
            return asdict(job) if job is not None else None

    def start_compare(
        self,
        *,
        project: str,
        run_id: str,
        window: str = "auto",
        compare_with_run_id: str | None = None,
    ) -> dict:
        if project != "rustle":
            raise ValueError("compare-run-pnl is only supported for rustle runs")
        if self._rustle_root is None or self._rustle_cwd is None:
            raise RuntimeError("rustle_runs_dir and rustle_cwd must be configured to run compare-run-pnl")

        found = find_run(self._rustle_root, None, "rustle", run_id, cwd=self._rustle_cwd)
        if found is None:
            raise LookupError(f"run not found: {project}/{run_id}")
        run_dir, manifest = found

        second_run_dir: Path | None = None
        second_label: str | None = None
        if compare_with_run_id:
            found_b = find_run(self._rustle_root, None, "rustle", compare_with_run_id, cwd=self._rustle_cwd)
            if found_b is None:
                raise LookupError(f"comparison run not found: {project}/{compare_with_run_id}")
            second_run_dir, manifest_b = found_b
            second_label = _config_label(second_run_dir, self._rustle_root, manifest_b, "rustle") or compare_with_run_id

        with self._lock:
            existing = self._jobs_by_run.get((project, run_id))
            if existing is not None and existing.status == "running":
                return asdict(existing)

            config_name = _config_label(run_dir, self._rustle_root, manifest, "rustle") or run_id
            run_date = _infer_rustle_date(run_dir, manifest)
            prompt = build_compare_prompt(
                config_name=config_name,
                run_date=run_date,
                run_dir=run_dir,
                run_type=manifest.get("run_type", "live"),
                window=window,
                second_run_dir=second_run_dir,
                second_label=second_label,
            )

            job = ClaudeCompareJob(
                job_id=f"cmp-{uuid.uuid4().hex[:10]}",
                project=project,
                run_id=run_id,
                config_name=config_name,
                run_date=run_date,
                window=window,
                status="running",
                started_at=time.time(),
            )
            self._jobs_by_run[(project, run_id)] = job

        thread = threading.Thread(
            target=self._run_subprocess,
            args=(job, prompt, self._rustle_cwd),
            daemon=True,
        )
        thread.start()
        return asdict(job)

    def _run_subprocess(self, job: ClaudeCompareJob, prompt: str, cwd: Path) -> None:
        argv = shlex.split(self._claude_cmd) + [prompt]
        env = os.environ.copy()
        if self._log_identity is not None:
            env.setdefault("TT_LOG_IDENTITY", str(self._log_identity))

        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            with self._lock:
                job.status = "failed"
                job.ended_at = time.time()
                job.error = f"Failed to spawn Claude CLI ({argv[0]}): {exc}"
            return

        combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        urls = extract_artifact_urls(combined)

        with self._lock:
            job.output = combined
            job.urls = urls
            job.artifact_url = urls[0] if urls else None
            job.ended_at = time.time()
            if proc.returncode == 0:
                job.status = "succeeded"
            else:
                job.status = "failed"
                job.error = proc.stderr.strip() or proc.stdout.strip() or f"Process exited with code {proc.returncode}"
