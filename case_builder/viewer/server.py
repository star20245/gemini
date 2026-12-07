"""Zero-dependency stdlib HTTP server for live Code2Req progress and artifact viewing."""
from __future__ import annotations

import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import webbrowser

from .events import DEFAULT_EVENTS_FILENAME, read_events

logger = logging.getLogger(__name__)

_DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "dashboard.html"
_MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
_MAX_LIVE_EVENTS_TAIL = 2000


def _file_meta(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"exists": False, "size_bytes": 0, "updated_at": None}
    try:
        st = path.stat()
        return {
            "exists": True,
            "size_bytes": int(st.st_size),
            "updated_at": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(timespec="seconds"),
        }
    except OSError:
        return {"exists": False, "size_bytes": 0, "updated_at": None}


def _safe_load_json(path: Path) -> Optional[Any]:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _discover_audit_path(project_root: Path, output_dir: Path, explicit: Optional[Path] = None) -> Optional[Path]:
    if explicit is not None and explicit.is_file():
        return explicit
    candidates = [
        output_dir / "audit_report.json",
        project_root / "audit_report.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    found: List[Path] = []
    for base in (output_dir, project_root):
        if base.is_dir():
            for p in base.glob("audit*.json"):
                if p.is_file():
                    found.append(p)
    if not found:
        return None
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0]


def _count_yaml_rules(rules_path: Path) -> int:
    if not rules_path.is_file():
        return 0
    try:
        text = rules_path.read_text(encoding="utf-8")
    except OSError:
        return 0
    try:
        import yaml  # Optional; project ships PyYAML, fallback keeps stdlib purity.

        raw = yaml.safe_load(text)
        if isinstance(raw, dict) and isinstance(raw.get("rules"), list):
            return len(raw["rules"])
        if isinstance(raw, list):
            return len(raw)
        return 0
    except Exception:
        return len(re.findall(r"^\s*-\s+id\s*:", text, flags=re.M))


def _summarize_facts(facts_path: Path) -> Dict[str, Any]:
    meta = _file_meta(facts_path)
    counts: Dict[str, int] = {}
    raw = _safe_load_json(facts_path)
    if isinstance(raw, dict):
        items = raw.get("facts")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    kind = str(it.get("kind") or "unknown")
                    counts[kind] = counts.get(kind, 0) + 1
        elif isinstance(items, dict):
            for it in items.values():
                if isinstance(it, dict):
                    kind = str(it.get("kind") or "unknown")
                    counts[kind] = counts.get(kind, 0) + 1
    meta["by_kind"] = counts
    meta["total"] = sum(counts.values())
    return meta


def _summarize_asset(
    asset: Dict[str, Any],
    *,
    status: str,
    json_rel: str,
    md_rel: str,
    updated_at: Optional[str] = None,
) -> Dict[str, Any]:
    meta = asset.get("agent_metadata") or {}
    verdicts = meta.get("semantic_verdicts") or []
    sup = sum(1 for v in verdicts if isinstance(v, dict) and str(v.get("verdict") or "").upper() == "SUPPORTED")
    con = sum(1 for v in verdicts if isinstance(v, dict) and str(v.get("verdict") or "").upper() == "CONTRADICTED")
    unv = sum(1 for v in verdicts if isinstance(v, dict) and str(v.get("verdict") or "").upper() == "UNVERIFIABLE")
    lint = meta.get("rule_lint") or {}
    key = str(asset.get("menu_path") or asset.get("feature_name") or asset.get("entry_path") or json_rel)
    return {
        "key": key,
        "feature_name": str(asset.get("feature_name") or key),
        "menu_path": str(asset.get("menu_path") or asset.get("entry_path") or ""),
        "menu_breadcrumb": str(asset.get("menu_breadcrumb") or ""),
        "api_endpoint": str(asset.get("api_endpoint") or ""),
        "status": status,
        "current_stage": "DONE" if status == "passed" else ("REJECTED" if status == "rejected" else ""),
        "current_turn": len(meta.get("critic_history") or []) or None,
        "live_detail": str(meta.get("delivery_rejection") or ""),
        "duration_ms": meta.get("duration_ms"),
        "steps_taken": meta.get("steps_taken"),
        "critic_passed": meta.get("critic_passed"),
        "critic_first_pass": meta.get("critic_first_pass"),
        "grounding_score": meta.get("grounding_score"),
        "semantic_verified_ratio": meta.get("semantic_verified_ratio"),
        "rules_count": len(asset.get("business_rules") or []),
        "cases_count": len(asset.get("test_cases") or []),
        "supported_count": sup,
        "contradicted_count": con,
        "unverifiable_count": unv,
        "applied_rules": list(meta.get("applied_rules") or []),
        "stage2_invalidated": bool(meta.get("stage2_invalidated")),
        "rule_lint_warnings": int(lint.get("total_warnings") or 0),
        "rejected_samples_count": len(meta.get("rejected_samples") or []),
        "json_rel_path": json_rel,
        "md_rel_path": md_rel,
        "updated_at": updated_at,
    }


def _collect_disk_entries(output_dir: Path) -> Dict[str, Dict[str, Any]]:
    entries: Dict[str, Dict[str, Any]] = {}

    all_json_path = output_dir / "all_test_cases.json"
    all_raw = _safe_load_json(all_json_path)
    all_mtime = _file_meta(all_json_path)["updated_at"]
    if isinstance(all_raw, list):
        for item in all_raw:
            if not isinstance(item, dict):
                continue
            rel_md = str((item.get("agent_metadata") or {}).get("feature_file") or "")
            rel_json = (rel_md[:-3] + ".json") if rel_md.endswith(".md") else ""
            row = _summarize_asset(
                item,
                status="passed" if (item.get("agent_metadata") or {}).get("critic_passed") is not False else "rejected",
                json_rel=f"output/{rel_json}" if rel_json and (output_dir / rel_json).is_file() else "output/all_test_cases.json",
                md_rel=f"output/{rel_md}" if rel_md and (output_dir / rel_md).is_file() else "",
                updated_at=all_mtime,
            )
            entries[row["key"]] = row

    features_dir = output_dir / "features"
    if features_dir.is_dir():
        for jp in sorted(features_dir.glob("*.json")):
            obj = _safe_load_json(jp)
            if not isinstance(obj, dict):
                continue
            md_cand = jp.with_suffix(".md")
            rel_json = f"output/features/{jp.name}"
            rel_md = f"output/features/{md_cand.name}" if md_cand.is_file() else ""
            row = _summarize_asset(
                obj,
                status="passed" if (obj.get("agent_metadata") or {}).get("critic_passed") is not False else "rejected",
                json_rel=rel_json,
                md_rel=rel_md,
                updated_at=_file_meta(jp)["updated_at"],
            )
            entries[row["key"]] = row

    drafts_dir = output_dir / "drafts"
    if drafts_dir.is_dir():
        for dp in sorted(drafts_dir.glob("*.json")):
            obj = _safe_load_json(dp)
            if not isinstance(obj, dict):
                continue
            row = _summarize_asset(
                obj,
                status="rejected",
                json_rel=f"output/drafts/{dp.name}",
                md_rel="",
                updated_at=_file_meta(dp)["updated_at"],
            )
            entries[row["key"]] = row

    return entries


def _overlay_live_events(
    entries: Dict[str, Dict[str, Any]],
    events_path: Path,
) -> Tuple[Dict[str, Any], int]:
    events, next_offset, _ = read_events(events_path, offset=0, limit=_MAX_LIVE_EVENTS_TAIL)
    live_info: Dict[str, Any] = {
        "active_run_id": "",
        "run_status": "idle",
        "started_at": None,
        "updated_at": None,
        "events_count": len(events),
        "events_offset": next_offset,
    }
    if not events:
        return live_info, next_offset

    # Focus live overlay on the latest run_id in the event stream.
    latest_run_id = ""
    for ev in reversed(events):
        if ev.get("run_id"):
            latest_run_id = str(ev["run_id"])
            break
    live_info["active_run_id"] = latest_run_id
    run_events = [e for e in events if not latest_run_id or str(e.get("run_id") or "") == latest_run_id]

    by_name = {row["feature_name"]: k for k, row in entries.items()}
    by_route = {row["menu_path"]: k for k, row in entries.items() if row.get("menu_path")}

    for ev in run_events:
        etype = str(ev.get("event") or "").lower()
        ts = ev.get("ts")
        if live_info["started_at"] is None and ts:
            live_info["started_at"] = ts
        if ts:
            live_info["updated_at"] = ts

        if etype == "run_start":
            live_info["run_status"] = "running"
            continue
        if etype == "run_end":
            live_info["run_status"] = str(ev.get("status") or "completed")
            continue

        entry_name = str(ev.get("entry") or "").strip()
        route = str(ev.get("route") or "").strip()
        if not entry_name and not route:
            continue

        target_key = (
            (route if route in entries else None)
            or (entry_name if entry_name in entries else None)
            or by_route.get(route)
            or by_name.get(entry_name)
            or route
            or entry_name
        )
        if target_key not in entries:
            entries[target_key] = {
                "key": target_key,
                "feature_name": entry_name or target_key,
                "menu_path": route,
                "menu_breadcrumb": "",
                "api_endpoint": "",
                "status": "queued",
                "current_stage": "",
                "current_turn": None,
                "live_detail": "",
                "duration_ms": None,
                "steps_taken": None,
                "critic_passed": None,
                "critic_first_pass": None,
                "grounding_score": None,
                "semantic_verified_ratio": None,
                "rules_count": 0,
                "cases_count": 0,
                "supported_count": 0,
                "contradicted_count": 0,
                "unverifiable_count": 0,
                "applied_rules": [],
                "stage2_invalidated": False,
                "rule_lint_warnings": 0,
                "rejected_samples_count": 0,
                "json_rel_path": "",
                "md_rel_path": "",
                "updated_at": ts,
            }
            by_name[entries[target_key]["feature_name"]] = target_key
            if route:
                by_route[route] = target_key

        row = entries[target_key]
        if ts:
            row["updated_at"] = ts
        if etype in ("entry_start", "stage", "critic"):
            row["status"] = "running"
            if live_info["run_status"] == "idle":
                live_info["run_status"] = "running"
            if ev.get("stage"):
                row["current_stage"] = str(ev["stage"])
            if ev.get("turn") is not None:
                row["current_turn"] = int(ev["turn"])
            if ev.get("detail"):
                row["live_detail"] = str(ev["detail"])
        elif etype == "entry_done":
            ev_status = str(ev.get("status") or "passed").lower()
            row["status"] = "rejected" if ev_status in ("rejected", "failed") else "passed"
            row["current_stage"] = "DONE" if row["status"] == "passed" else "REJECTED"
            if ev.get("detail"):
                row["live_detail"] = str(ev["detail"])
        elif etype == "entry_failed":
            row["status"] = "rejected"
            row["current_stage"] = "FAILED"
            if ev.get("detail"):
                row["live_detail"] = str(ev["detail"])

    return live_info, next_offset


def build_project_state(
    project_root: str | Path,
    *,
    output_dir: Optional[str | Path] = None,
    audit_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Build a complete read-only snapshot of stages, artifacts, entries, and diagnostics."""
    proj = Path(project_root).resolve()
    out = Path(output_dir).resolve() if output_dir else (proj / "output_cases")
    aud = _discover_audit_path(proj, out, Path(audit_path).resolve() if audit_path else None)

    codegraph_db = proj / ".codegraph" / "codegraph.db"
    profile_yml = proj / ".casebuilder.yml"
    facts_json = proj / ".casebuilder" / "facts.json"
    rules_yml = proj / ".casebuilder" / "rules.yml"
    human_fb = proj / ".casebuilder" / "human_feedback.md"

    run_summary_path = out / "run_summary.json"
    learn_report_path = out / "learn_report.md"
    events_path = out / DEFAULT_EVENTS_FILENAME

    entries_map = _collect_disk_entries(out)
    live_info, _ = _overlay_live_events(entries_map, events_path)

    status_rank = {"running": 0, "rejected": 1, "queued": 2, "passed": 3}
    entries_list = sorted(
        entries_map.values(),
        key=lambda r: (status_rank.get(r["status"], 9), str(r.get("feature_name") or "").lower()),
    )

    counts = {
        "total": len(entries_list),
        "running": sum(1 for r in entries_list if r["status"] == "running"),
        "passed": sum(1 for r in entries_list if r["status"] == "passed"),
        "rejected": sum(1 for r in entries_list if r["status"] == "rejected"),
        "queued": sum(1 for r in entries_list if r["status"] == "queued"),
    }

    run_summary = _safe_load_json(run_summary_path)
    audit_data = _safe_load_json(aud) if aud is not None else None

    learn_meta = _file_meta(learn_report_path)
    learn_clusters = 0
    if learn_meta["exists"]:
        try:
            ltxt = learn_report_path.read_text(encoding="utf-8")
            learn_clusters = len(re.findall(r"^##\s+\[桶\s+[ABC]\]", ltxt, flags=re.M))
        except OSError:
            learn_clusters = 0
    learn_meta["clusters_count"] = learn_clusters
    learn_meta["rel_path"] = "output/learn_report.md" if learn_meta["exists"] else ""

    facts_meta = _summarize_facts(facts_json)
    rules_meta = _file_meta(rules_yml)
    rules_meta["rules_count"] = _count_yaml_rules(rules_yml)

    delivery_files = [
        ("README.md", out / "README.md"),
        ("GLOBAL_BASELINE.md", out / "GLOBAL_BASELINE.md"),
        ("DATA_DICTIONARY.md", out / "DATA_DICTIONARY.md"),
        ("all_test_cases.json", out / "all_test_cases.json"),
        ("test_cases_matrix.csv", out / "test_cases_matrix.csv"),
        ("run_summary.json", run_summary_path),
    ]
    delivery_status = [
        {"name": name, "rel_path": f"output/{name}", **_file_meta(path)}
        for name, path in delivery_files
    ]

    stages = [
        {
            "id": "stage0",
            "order": 0,
            "name": "图谱索引",
            "command": "codegraph init / sync",
            "ready": codegraph_db.is_file(),
            "detail": f"{round(codegraph_db.stat().st_size / 1024, 1)} KB" if codegraph_db.is_file() else "未索引",
        },
        {
            "id": "stage1",
            "order": 1,
            "name": "离线体检",
            "command": "code2req audit",
            "ready": audit_data is not None,
            "detail": (
                f"{len(audit_data.get('clusters') or [])} 个聚类"
                if isinstance(audit_data, dict)
                else "未生成"
            ),
        },
        {
            "id": "stage2",
            "order": 2,
            "name": "事实与规则",
            "command": "profile / rules.yml",
            "ready": any(p.is_file() for p in (profile_yml, facts_json, rules_yml, human_fb)),
            "detail": f"事实 {facts_meta['total']} · 规则 {rules_meta['rules_count']}",
        },
        {
            "id": "stage3",
            "order": 3,
            "name": "单页调查门禁",
            "command": "code2req all / build",
            "ready": counts["total"] > 0,
            "running": counts["running"] > 0,
            "detail": f"通过 {counts['passed']} / 驳回 {counts['rejected']}" + (f" / 运行 {counts['running']}" if counts["running"] else ""),
        },
        {
            "id": "stage4",
            "order": 4,
            "name": "汇总与账单",
            "command": "all 收尾 / export",
            "ready": isinstance(run_summary, dict) or (out / "README.md").is_file(),
            "detail": (
                f"{run_summary.get('elapsed_seconds', 0)}s"
                if isinstance(run_summary, dict)
                else ("已导出" if (out / "README.md").is_file() else "待生成")
            ),
        },
        {
            "id": "stage5",
            "order": 5,
            "name": "离线诊断闭环",
            "command": "code2req learn",
            "ready": learn_meta["exists"],
            "detail": f"{learn_clusters} 项高频错" if learn_meta["exists"] else "未运行",
        },
    ]

    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "project_root": str(proj),
        "project_name": proj.name,
        "output_dir": str(out),
        "audit_file": str(aud) if aud is not None else "",
        "live": live_info,
        "stages": stages,
        "counts": counts,
        "entries": entries_list,
        "run_summary": run_summary if isinstance(run_summary, dict) else None,
        "audit": audit_data if isinstance(audit_data, dict) else None,
        "learn": learn_meta,
        "delivery": delivery_status,
        "config_artifacts": {
            "profile_yml": {"rel_path": "project/.casebuilder.yml", **_file_meta(profile_yml)},
            "facts_json": {"rel_path": "project/.casebuilder/facts.json", **facts_meta},
            "rules_yml": {"rel_path": "project/.casebuilder/rules.yml", **rules_meta},
            "human_feedback": {"rel_path": "project/.casebuilder/human_feedback.md", **_file_meta(human_fb)},
        },
    }


def resolve_allowed_artifact(
    rel_path: str,
    *,
    project_root: Path,
    output_dir: Path,
    audit_path: Optional[Path] = None,
) -> Optional[Path]:
    """Safely resolve a virtual artifact path within strict allowlisted directories."""
    raw = (rel_path or "").replace("\\", "/").strip().lstrip("/")
    if not raw or "\x00" in raw:
        return None
    parts = [p for p in raw.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None

    if raw == "audit":
        aud = _discover_audit_path(project_root, output_dir, audit_path)
        return aud if (aud is not None and aud.is_file()) else None

    if parts[0] == "output" and len(parts) >= 2:
        base = output_dir.resolve()
        target = (base / Path(*parts[1:])).resolve()
        if target.is_relative_to(base) and target.is_file():
            return target
        return None

    if parts[0] == "project" and len(parts) >= 2:
        sub = "/".join(parts[1:])
        allowed = (
            sub == ".casebuilder.yml"
            or sub.startswith(".casebuilder/")
            or (len(parts) == 2 and parts[1].startswith("audit") and parts[1].endswith(".json"))
        )
        if not allowed:
            return None
        base = project_root.resolve()
        target = (base / Path(*parts[1:])).resolve()
        if target.is_relative_to(base) and target.is_file():
            return target
        return None

    return None


class ViewerServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        *,
        project_root: str | Path,
        output_dir: Optional[str | Path] = None,
        audit_path: Optional[str | Path] = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.output_dir = Path(output_dir).resolve() if output_dir else (self.project_root / "output_cases")
        self.audit_path = Path(audit_path).resolve() if audit_path else None
        super().__init__(server_address, _ViewerRequestHandler)


class _ViewerRequestHandler(BaseHTTPRequestHandler):
    server: ViewerServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("[ViewerHTTP] " + format, *args)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route in ("/", "/index.html"):
            try:
                html_bytes = _DASHBOARD_HTML_PATH.read_bytes()
            except OSError as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"dashboard.html missing: {exc}"})
                return
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_bytes)
            return

        if route == "/api/state":
            state = build_project_state(
                self.server.project_root,
                output_dir=self.server.output_dir,
                audit_path=self.server.audit_path,
            )
            self._send_json(HTTPStatus.OK, state)
            return

        if route == "/api/events":
            raw_off = (qs.get("offset") or ["0"])[0]
            raw_lim = (qs.get("limit") or ["500"])[0]
            try:
                offset = max(0, int(raw_off))
            except ValueError:
                offset = 0
            try:
                limit = max(1, min(2000, int(raw_lim)))
            except ValueError:
                limit = 500
            events_path = self.server.output_dir / DEFAULT_EVENTS_FILENAME
            events, next_offset, reset = read_events(events_path, offset=offset, limit=limit)
            self._send_json(
                HTTPStatus.OK,
                {
                    "events": events,
                    "offset": next_offset,
                    "reset": reset,
                    "exists": events_path.is_file(),
                },
            )
            return

        if route == "/api/artifact":
            rel = (qs.get("path") or [""])[0]
            target = resolve_allowed_artifact(
                rel,
                project_root=self.server.project_root,
                output_dir=self.server.output_dir,
                audit_path=self.server.audit_path,
            )
            if target is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Artifact not found or path not allowed"})
                return
            try:
                raw = target.read_bytes()
            except OSError as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            truncated = len(raw) > _MAX_ARTIFACT_BYTES
            text = raw[:_MAX_ARTIFACT_BYTES].decode("utf-8", errors="replace")
            payload: Dict[str, Any] = {
                "path": rel,
                "name": target.name,
                "suffix": target.suffix.lower(),
                "size_bytes": len(raw),
                "truncated": truncated,
                "content": text,
            }
            if target.suffix.lower() == ".json" and not truncated:
                try:
                    payload["parsed"] = json.loads(text)
                except ValueError:
                    pass
            self._send_json(HTTPStatus.OK, payload)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def create_viewer_server(
    project_root: str | Path,
    *,
    output_dir: Optional[str | Path] = None,
    audit_path: Optional[str | Path] = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ViewerServer:
    return ViewerServer(
        (host, int(port)),
        project_root=project_root,
        output_dir=output_dir,
        audit_path=audit_path,
    )


def serve_viewer(
    project_root: str | Path,
    *,
    output_dir: Optional[str | Path] = None,
    audit_path: Optional[str | Path] = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    srv = create_viewer_server(
        project_root=project_root,
        output_dir=output_dir,
        audit_path=audit_path,
        host=host,
        port=port,
    )
    actual_port = srv.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"[Code2Req Viewer] 实时追踪看板已启动: {url}")
    print(f"  目标工程: {srv.project_root}")
    print(f"  产物目录: {srv.output_dir}")
    print("  按 Ctrl+C 退出。")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[Code2Req Viewer] 已停止。")
    finally:
        srv.server_close()
