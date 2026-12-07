"""Zero-dependency real-time progress tracker and read-only artifact dashboard."""
from .events import (
    DEFAULT_EVENTS_FILENAME,
    RunEventSink,
    bind_event_sink,
    emit_run_event,
    get_current_event_sink,
    read_events,
)
from .server import ViewerServer, build_project_state, create_viewer_server, serve_viewer

__all__ = [
    "DEFAULT_EVENTS_FILENAME",
    "RunEventSink",
    "ViewerServer",
    "bind_event_sink",
    "build_project_state",
    "create_viewer_server",
    "emit_run_event",
    "get_current_event_sink",
    "read_events",
    "serve_viewer",
]
