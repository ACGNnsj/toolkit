import multiprocessing
import os

import uvicorn

from .app import create_app
from .single_instance import AlreadyRunning, SingleInstance


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def main():
    multiprocessing.freeze_support()
    try:
        with SingleInstance():
            uvicorn.run(
                create_app(),
                host=DEFAULT_HOST,
                port=int(os.environ.get("WEIBO_PORT", DEFAULT_PORT)),
                log_level="info",
            )
    except AlreadyRunning as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
