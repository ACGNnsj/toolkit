"""Production onedir entry: equivalent to `python -m weibo_report`.

Delegates to weibo_report.__main__:main (SingleInstance +
uvicorn.run(create_app(), host=127.0.0.1, port=WEIBO_PORT or 8000)).
Probe smoke hooks from the disposable probe build do not belong here.
"""
import multiprocessing


if __name__ == "__main__":
    multiprocessing.freeze_support()
    from weibo_report.__main__ import main
    main()
