from fastapi import FastAPI
from fastapi.responses import HTMLResponse


def create_app() -> FastAPI:
    app = FastAPI(
        title="微博批量举报本地工具",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "mode": "fixture",
            "real_submission_enabled": False,
        }

    @app.get("/", response_class=HTMLResponse)
    def index():
        return """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>微博批量举报本地工具</title></head>
<body>
  <main>
    <h1>微博批量举报本地工具</h1>
    <p>P0 工程基线已启动；真实微博提交禁用。</p>
  </main>
</body>
</html>"""

    return app
