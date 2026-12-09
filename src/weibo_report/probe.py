"""Read-only probe for the real Weibo complaint form.

Usage:
    python -m weibo_report.probe --url <post url> --type "一级类型/具体原因" \\
        --explanation "说明" [--evidence "参考来源链接"]

The probe fills the complaint form, screenshots the prepared page and never
clicks the submit control.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path

from .browser import resolve_executable
from .weibo_adapter import REAL_REPORT_BASE, WeiboAdapter

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class _ProbeTask:
    def __init__(self, url, report_type, explanation, evidence):
        self.id = 0
        self.original_url = url
        self.report_type = report_type
        self.explanation = explanation
        self.evidence = evidence


async def run(args):
    data_dir = Path(os.environ.get("WEIBO_REPORT_DATA_DIR", PROJECT_ROOT / "data"))
    adapter = WeiboAdapter(
        base_url=os.environ.get("WEIBO_REPORT_BASE", REAL_REPORT_BASE),
        profile_dir=data_dir / "chromium-profile",
        cookies_path=data_dir / "session" / "weibo-cookies.json",
        headless=args.headless,
        executable_path=resolve_executable(os.environ.get("WEIBO_CHROMIUM_EXECUTABLE")),
        submit_enabled=False,
    )
    task = _ProbeTask(args.url, args.type, args.explanation, args.evidence)
    artifact_dir = Path(args.artifact_dir or (data_dir / "artifacts"))
    try:
        info = await adapter.prepare(task, artifact_dir)
    finally:
        await adapter.close()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if "halted" not in info else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="微博投诉表单只读探测")
    parser.add_argument("--url", required=True)
    parser.add_argument("--type", dest="type", required=True)
    parser.add_argument("--explanation", required=True)
    parser.add_argument("--evidence", default="")
    parser.add_argument("--artifact-dir", default=None)
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())