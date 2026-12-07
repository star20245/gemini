"""Run the read-only live tracker directly: `python -m case_builder.viewer --project <dir>`."""
from __future__ import annotations

import argparse
from typing import Optional, Sequence

from .server import serve_viewer


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Code2Req 轻量级实时进度与产物追踪看板（零外部依赖）")
    parser.add_argument("--project", default=".", help="目标工程根目录 (默认当前目录)")
    parser.add_argument("--output", default=None, help="产物输出目录 (默认 <project>/output_cases)")
    parser.add_argument("--audit", default=None, help="可选：指定 audit_report.json 路径")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址 (默认 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="监听端口 (默认 8765)")
    parser.add_argument("--open", dest="open_browser", action="store_true", default=False, help="启动后自动打开浏览器")
    args = parser.parse_args(argv)
    serve_viewer(
        project_root=args.project,
        output_dir=args.output,
        audit_path=args.audit,
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
    )


if __name__ == "__main__":
    main()
