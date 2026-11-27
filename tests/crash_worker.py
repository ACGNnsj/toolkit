import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.core import ReportService, SQLiteStore, SubmissionResult


class BlockingSubmitter:
    def __init__(self, marker):
        self.marker = Path(marker)

    async def submit(self, task, artifact_dir, on_click):
        on_click()
        self.marker.write_text("click boundary persisted", encoding="utf-8")
        await asyncio.sleep(3600)
        return SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN")


async def main():
    db_path, marker = sys.argv[1:3]
    store = SQLiteStore(db_path)
    service = ReportService(store, BlockingSubmitter(marker), Path(db_path).parent / "artifacts")
    store.set_paused(False)
    task = service.import_urls(["https://weibo.com/123/Crash01"])[0]
    service.update_material(
        task.id, report_type="不实信息", explanation="crash fixture", evidence="crash evidence"
    )
    task = service.store.get_task(task.id)
    service.confirm(task.id, expected_material_hash=task.material_hash)
    await service.execute_current(task.id)


if __name__ == "__main__":
    asyncio.run(main())
