"""Unified Artifacts store: combines markdown research notes/reports on disk
with saved Live-vs-Backtest PnL comparison reports.

Markdown files live under ``settings.artifacts_dir`` (``*.md``) with optional
``---`` YAML-style frontmatter:

    ---
    title: 5-Strategy VN30F1M Bar Portfolio Report
    kind: research
    date: 2026-11-23
    tags: vn30f1m, bar-strategy, portfolio, mean-reversion
    summary: 7-year scan and 2026 L2 replay of 5 orthogonal bar strategies.
    metric: +1,244 pts
    ---
    # Markdown body ...
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .pnl_report import PnLReportManager

ALLOWED_KINDS = {"research", "note", "pnl_report"}
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _normalize_date(raw: str | None) -> str:
    if not raw:
        return ""
    digits = re.sub(r"[^0-9]", "", raw.strip())
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return raw.strip()


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse lightweight key: value frontmatter delimited by ``---`` lines."""
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, text

    meta: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if not key:
            continue
        if key == "tags":
            val = val.strip("[]")
            meta["tags"] = [t.strip().strip("\"'") for t in val.split(",") if t.strip()]
        else:
            meta[key] = val.strip("\"'")
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _render_frontmatter(meta: dict[str, Any], body: str) -> str:
    lines = ["---"]
    for key in ("title", "kind", "date", "tags", "summary", "metric"):
        val = meta.get(key)
        if key == "tags":
            tags = [str(t).strip() for t in (val or []) if str(t).strip()]
            if tags:
                lines.append(f"tags: {', '.join(tags)}")
        elif val:
            lines.append(f"{key}: {val}")
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + body.rstrip() + "\n"


def _slugify(title: str) -> str:
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")
    return slug[:64] or "note"


def _extract_first_heading(body: str, fallback: str) -> str:
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return fallback


class ArtifactStore:
    def __init__(self, artifacts_dir: Path, pnl_reports: PnLReportManager) -> None:
        self._dir = artifacts_dir
        self._pnl = pnl_reports

    def _safe_md_path(self, artifact_id: str) -> Path | None:
        if not artifact_id or "/" in artifact_id or "\\" in artifact_id or ".." in artifact_id:
            return None
        stem = artifact_id[:-3] if artifact_id.endswith(".md") else artifact_id
        candidate = (self._dir / f"{stem}.md").resolve()
        root = self._dir.resolve()
        if candidate.parent != root:
            return None
        return candidate

    def _load_md_file(self, path: Path, include_content: bool = False) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8")
            stat = path.stat()
        except OSError:
            return None
        meta, body = _parse_frontmatter(raw)
        artifact_id = f"doc-{path.stem}"
        kind = str(meta.get("kind") or "research").lower()
        if kind not in ("research", "note"):
            kind = "research"
        title = str(meta.get("title") or _extract_first_heading(body, path.stem))
        date_str = _normalize_date(meta.get("date"))
        if not date_str:
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", path.stem)
            if m:
                date_str = m.group(1)
            else:
                date_str = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d")
        tags = list(meta.get("tags") or [])
        summary = str(meta.get("summary") or "")
        if not summary:
            for line in body.splitlines():
                s = line.strip()
                if s and not s.startswith("#") and not s.startswith("```") and not s.startswith("|"):
                    summary = s[:180]
                    break
        metric = str(meta.get("metric") or "")
        item: dict[str, Any] = {
            "artifact_id": artifact_id,
            "kind": kind,
            "title": title,
            "date": date_str,
            "tags": tags,
            "summary": summary,
            "metric": metric,
            "status": "published",
            "created_at": stat.st_mtime,
            "filename": path.name,
            "_search_blob": f"{title}\n{summary}\n{' '.join(tags)}\n{date_str}\n{body}".lower(),
        }
        if include_content:
            item["content"] = body
        return item

    def _pnl_to_artifact(self, rep: dict[str, Any], include_detail: bool = False) -> dict[str, Any]:
        date_str = _normalize_date(rep.get("date"))
        summary_obj = rep.get("summary") or {}
        gap = summary_obj.get("gap_live_minus_bt")
        metric = f"Δ {gap:+.2f}" if isinstance(gap, (int, float)) and rep.get("status") == "succeeded" else ""
        tags: list[str] = ["pnl-compare"]
        if rep.get("symbol"):
            tags.append(str(rep["symbol"]))
        for cfg in rep.get("config_names") or []:
            if cfg not in tags:
                tags.append(str(cfg))
        findings = rep.get("findings") or []
        summary_text = findings[0][:180] if findings else f"{len(rep.get('segments') or [])} window(s) · {rep.get('window_spec', 'auto')}"
        item: dict[str, Any] = {
            "artifact_id": rep["report_id"],
            "kind": "pnl_report",
            "title": rep.get("title") or rep["report_id"],
            "date": date_str,
            "tags": tags,
            "summary": summary_text,
            "metric": metric,
            "status": rep.get("status", "succeeded"),
            "created_at": float(rep.get("created_at") or 0.0),
            "_search_blob": " ".join(
                [
                    str(rep.get("title") or ""),
                    date_str,
                    " ".join(tags),
                    " ".join(findings),
                    " ".join(rep.get("notes") or []),
                ]
            ).lower(),
        }
        if include_detail:
            item["pnl_report"] = rep
        return item

    def list_artifacts(
        self,
        *,
        kind: str | None = None,
        q: str | None = None,
        tag: str | None = None,
        date: str | None = None,
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if self._dir.is_dir():
            for path in sorted(self._dir.glob("*.md")):
                loaded = self._load_md_file(path, include_content=False)
                if loaded is not None:
                    items.append(loaded)

        for rep in self._pnl.list_reports(date=None):
            items.append(self._pnl_to_artifact(rep, include_detail=False))

        all_tags = sorted({t for it in items for t in it.get("tags", []) if t})

        norm_kind = (kind or "").strip().lower()
        norm_q = (q or "").strip().lower()
        norm_tag = (tag or "").strip().lower()
        norm_date = _normalize_date(date)

        filtered: list[dict[str, Any]] = []
        for it in items:
            if norm_kind and it["kind"] != norm_kind:
                continue
            if norm_date and it["date"] != norm_date:
                continue
            if norm_tag and not any(t.lower() == norm_tag for t in it.get("tags", [])):
                continue
            if norm_q and norm_q not in it.get("_search_blob", ""):
                continue
            clean = {k: v for k, v in it.items() if not k.startswith("_")}
            filtered.append(clean)

        filtered.sort(key=lambda x: (x.get("date", ""), x.get("created_at", 0.0)), reverse=True)
        return {"artifacts": filtered, "tags": all_tags}

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        if artifact_id.startswith("doc-"):
            path = self._safe_md_path(artifact_id[4:])
            if path is None or not path.is_file():
                return None
            item = self._load_md_file(path, include_content=True)
            if item is None:
                return None
            return {k: v for k, v in item.items() if not k.startswith("_")}

        rep = self._pnl.get_report(artifact_id)
        if rep is not None:
            item = self._pnl_to_artifact(rep, include_detail=True)
            return {k: v for k, v in item.items() if not k.startswith("_")}
        return None

    def create_artifact(
        self,
        *,
        title: str,
        content: str,
        kind: str = "research",
        date: str | None = None,
        tags: list[str] | None = None,
        summary: str = "",
        metric: str = "",
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("title is required")
        clean_kind = kind.strip().lower()
        if clean_kind not in ("research", "note"):
            raise ValueError("kind must be 'research' or 'note'")
        date_str = _normalize_date(date) or datetime.now().strftime("%Y-%m-%d")
        slug = _slugify(clean_title)
        self._dir.mkdir(parents=True, exist_ok=True)
        stem = f"{date_str}-{slug}"
        path = self._dir / f"{stem}.md"
        if path.exists():
            stem = f"{date_str}-{slug}-{int(time.time()) % 10000}"
            path = self._dir / f"{stem}.md"
        meta = {
            "title": clean_title,
            "kind": clean_kind,
            "date": date_str,
            "tags": tags or [],
            "summary": summary.strip(),
            "metric": metric.strip(),
        }
        path.write_text(_render_frontmatter(meta, content), encoding="utf-8")
        created = self._load_md_file(path, include_content=True)
        assert created is not None
        return {k: v for k, v in created.items() if not k.startswith("_")}

    def delete_artifact(self, artifact_id: str) -> bool:
        if artifact_id.startswith("doc-"):
            path = self._safe_md_path(artifact_id[4:])
            if path is None or not path.is_file():
                return False
            path.unlink()
            return True
        return self._pnl.delete_report(artifact_id)
