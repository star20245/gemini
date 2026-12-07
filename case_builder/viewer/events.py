"""Append-only JSONL run event sink and incremental byte-offset reader."""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import datetime
import json
import logging
from pathlib import Path
import threading
from typing import Any, Dict, Iterator, List, Optional, Tuple
import uuid

logger = logging.getLogger(__name__)

DEFAULT_EVENTS_FILENAME = "run_events.jsonl"

_CURRENT_EVENT_SINK: contextvars.ContextVar[Optional["RunEventSink"]] = contextvars.ContextVar(
    "case_builder_current_event_sink",
    default=None,
)


class RunEventSink:
    """Thread-safe, fail-silent append-only JSONL event writer for live tracking."""

    def __init__(
        self,
        output_dir: str | Path,
        *,
        run_id: Optional[str] = None,
        filename: str = DEFAULT_EVENTS_FILENAME,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.events_path = self.output_dir / filename
        self.run_id = run_id or f"run_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self._lock = threading.Lock()

    def emit(
        self,
        event: str,
        *,
        entry: str = "",
        route: str = "",
        stage: str = "",
        turn: Optional[int] = None,
        status: str = "",
        detail: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        record: Dict[str, Any] = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "run_id": self.run_id,
            "event": str(event or "").strip(),
        }
        if entry:
            record["entry"] = str(entry)
        if route:
            record["route"] = str(route)
        if stage:
            record["stage"] = str(stage)
        if turn is not None:
            record["turn"] = int(turn)
        if status:
            record["status"] = str(status)
        if detail:
            record["detail"] = str(detail)[:400]
        if extra:
            for k, v in extra.items():
                if k not in record:
                    record[k] = v

        line = json.dumps(record, ensure_ascii=False) + "\n"
        try:
            with self._lock:
                self.events_path.parent.mkdir(parents=True, exist_ok=True)
                with self.events_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
            return record
        except Exception as exc:
            logger.debug("[Viewer] 写入运行事件失败 (已静默降级): %s", exc)
            return None


def get_current_event_sink() -> Optional[RunEventSink]:
    return _CURRENT_EVENT_SINK.get()


@contextmanager
def bind_event_sink(sink: Optional[RunEventSink]) -> Iterator[Optional[RunEventSink]]:
    token = _CURRENT_EVENT_SINK.set(sink)
    try:
        yield sink
    finally:
        _CURRENT_EVENT_SINK.reset(token)


def emit_run_event(
    event: str,
    *,
    entry: str = "",
    route: str = "",
    stage: str = "",
    turn: Optional[int] = None,
    status: str = "",
    detail: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    sink = _CURRENT_EVENT_SINK.get()
    if sink is None:
        return None
    return sink.emit(
        event,
        entry=entry,
        route=route,
        stage=stage,
        turn=turn,
        status=status,
        detail=detail,
        extra=extra,
    )


def read_events(
    events_path: str | Path,
    *,
    offset: int = 0,
    limit: int = 500,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    """Read complete JSONL event lines starting at byte offset.

    Returns (events, next_offset, reset_occurred).
    Partial trailing lines without newline are left for the next poll.
    """
    path = Path(events_path)
    if not path.is_file():
        return [], 0, offset > 0

    try:
        size = path.stat().st_size
    except OSError:
        return [], max(0, int(offset)), False

    start = max(0, int(offset))
    reset = False
    if start > size:
        start = 0
        reset = True

    if start == size:
        return [], size, reset

    events: List[Dict[str, Any]] = []
    consumed = 0
    max_items = max(1, int(limit))
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            while len(events) < max_items:
                raw_line = fh.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    break
                consumed += len(raw_line)
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    events.append(obj)
    except OSError:
        return [], start, reset

    return events, start + consumed, reset
