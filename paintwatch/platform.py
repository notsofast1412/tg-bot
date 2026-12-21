from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys


def data_directory():
    if override := os.getenv("PAINTWATCH_DATA_DIR"):
        return Path(override).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "PaintWatch"
    return Path.home() / ".local" / "share" / "paintwatch-desktop"


class SecretStore:
    """DPAPI per Windows user. On other platforms secrets stay in RAM only."""

    def __init__(self, directory, filename="telegram.dpapi"):
        self.path = Path(directory) / filename
        self.memory = ""

    def read(self):
        if sys.platform != "win32":
            return self.memory
        if not self.path.exists():
            return ""
        return self._crypt(self.path.read_bytes(), False).decode("utf-8")

    def save(self, value):
        if sys.platform != "win32":
            self.memory = value
            return
        temporary = self.path.with_suffix(".tmp")
        temporary.write_bytes(self._crypt(value.encode("utf-8"), True))
        temporary.replace(self.path)

    def clear(self):
        self.path.unlink(missing_ok=True)
        self.memory = ""

    @staticmethod
    def _crypt(value, protect):
        class Blob(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("data", ctypes.POINTER(ctypes.c_ubyte)),
            ]

        buffer = ctypes.create_string_buffer(value)
        source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        target = Blob()
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if protect:
            ok = crypt.CryptProtectData(
                ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)
            )
        else:
            ok = crypt.CryptUnprotectData(
                ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)
            )
        if not ok:
            raise RuntimeError(
                "Не удалось открыть защищённый токен этого пользователя Windows"
            )
        try:
            return ctypes.string_at(target.data, target.size)
        finally:
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            kernel.LocalFree.restype = ctypes.c_void_p
            kernel.LocalFree(target.data)


@contextmanager
def instance_lock(directory):
    path = Path(directory) / "app.lock"
    file = path.open("a+b")
    if file.tell() == 0:
        file.write(b"0")
        file.flush()
    file.seek(0)
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError(
                    "PaintWatch уже запущен. Проверьте значок в трее"
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("PaintWatch уже запущен") from None
        yield
    finally:
        file.close()


def autostart(enabled):
    if sys.platform != "win32":
        raise ValueError("Автозапуск доступен в Windows")
    import subprocess
    import winreg

    if getattr(sys, "frozen", False):
        command = subprocess.list2cmdline([sys.executable, "--minimized"])
    else:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        command = subprocess.list2cmdline(
            [
                str(pythonw),
                str(Path(__file__).resolve().parent.parent / "run_app.py"),
                "--minimized",
            ]
        )
    with winreg.CreateKey(
        winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"
    ) as key:
        if enabled:
            winreg.SetValueEx(key, "PaintWatch", 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, "PaintWatch")
            except FileNotFoundError:
                pass


def chrome_windows():
    """Visible Chrome windows on this desktop, including minimized windows."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.FindWindowExW.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
    ]
    user.FindWindowExW.restype = wintypes.HWND
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetWindow.restype = wintypes.HWND
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongW.restype = wintypes.LONG
    user.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    # Edge and Electron also use Chrome_WidgetWin_1. Match the owning executable.
    window = None
    visited = set()
    while window := user.FindWindowExW(None, window, "Chrome_WidgetWin_1", None):
        if window in visited:
            raise RuntimeError("Список окон Chrome изменился")
        visited.add(window)
        if not user.IsWindowVisible(window):
            continue
        # Chrome also uses this class for owned tool windows (e.g. Translate).
        # Count ordinary windows separately even when they share the same PID.
        if user.GetWindowLongW(window, -20) & 0x80 and user.GetWindow(window, 4):
            continue  # GWL_EXSTYLE / WS_EX_TOOLWINDOW and GW_OWNER
        pid = wintypes.DWORD()
        if not user.GetWindowThreadProcessId(window, ctypes.byref(pid)):
            continue
        process = kernel.OpenProcess(
            0x1000, False, pid.value
        )  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            continue
        try:
            path = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(path))
            if kernel.QueryFullProcessImageNameW(
                process, 0, path, ctypes.byref(length)
            ):
                if Path(path.value).name.lower() == "chrome.exe":
                    yield window, pid.value, path.value
        finally:
            kernel.CloseHandle(process)


def chrome_window_open():
    return any(chrome_windows())


def open_normal_browser(url):
    import shutil
    import subprocess

    if sys.platform == "win32":
        for base in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            directory = os.getenv(base)
            if directory:
                path = Path(directory) / "Google/Chrome/Application/chrome.exe"
                if path.is_file():
                    subprocess.Popen([str(path), url])
                    return
    for name in ("chrome.exe", "google-chrome", "google-chrome-stable"):
        if path := shutil.which(name):
            subprocess.Popen([path, url])
            return
    raise RuntimeError("Google Chrome не найден. Установите Google Chrome и повторите.")


def extension_directory():
    base = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent.parent
    )
    return base / "extension"
