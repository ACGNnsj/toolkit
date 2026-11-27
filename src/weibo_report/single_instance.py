import ctypes
import os
from ctypes import wintypes


class AlreadyRunning(RuntimeError):
    pass


class SingleInstance:
    def __init__(self, name=r"Local\ToolkitWeiboBatchReport.SingleInstance"):
        self.name = name
        self.handle = None

    def __enter__(self):
        if os.name != "nt":
            raise RuntimeError("the single-instance guard currently requires Windows")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create_mutex.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ctypes.set_last_error(0)
        handle = create_mutex(None, False, self.name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            raise AlreadyRunning("另一个实例已在运行；未创建浏览器或工作线程。")
        self.handle = handle
        self._close_handle = kernel32.CloseHandle
        return self

    def __exit__(self, *_):
        if self.handle:
            self._close_handle(self.handle)
            self.handle = None
