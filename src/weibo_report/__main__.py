import uvicorn

from .app import create_app


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


if __name__ == "__main__":
    uvicorn.run(
        create_app(),
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        log_level="info",
    )
