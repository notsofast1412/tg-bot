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


def zephium_executable():
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Clients\StartMenuInternet\Zephium\shell\open\command",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "")
            registered = Path(value.strip().strip('"'))
            if registered.is_absolute() and registered.is_file():
                return registered
        except OSError:
            pass
        for base in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            if directory := os.getenv(base):
                for binary in ("zephium-desktop.exe", "Zephium.exe"):
                    path = Path(directory) / "Zephium" / binary
                    if path.is_file():
                        return path
    raise RuntimeError(
        "Zephium не найден. Запустите установленный Zephium в этом сеансе Windows"
    )


def open_normal_browser(url, browser="chrome"):
    import subprocess
    import webbrowser

    if browser == "zephium":
        try:
            subprocess.Popen([str(zephium_executable()), url])
        except OSError as error:
            raise RuntimeError("Windows не удалось запустить Zephium") from error
        return
    if sys.platform == "win32":
        suffix = (
            Path("Google/Chrome/Application/chrome.exe")
            if browser == "chrome"
            else Path("Microsoft/Edge/Application/msedge.exe")
        )
        for base in (
            os.getenv("PROGRAMFILES"),
            os.getenv("PROGRAMFILES(X86)"),
            os.getenv("LOCALAPPDATA"),
        ):
            if base and (path := Path(base) / suffix).is_file():
                subprocess.Popen([str(path), url])
                return
    webbrowser.open(url)


def extension_directory():
    base = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).resolve().parent.parent
    )
    return base / "extension"


def zephium_automation_command():
    shell = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    script = Path(__file__).with_name("zephium_cleanup.ps1").read_text(encoding="utf-8")
    return [str(shell), "-NoProfile", "-NonInteractive", "-STA", "-Command", script]


def close_zephium_siblings(token):
    """Close the visible tab rows in the Zephium sidebar containing the keeper."""
    import re
    import subprocess

    if sys.platform != "win32" or not re.fullmatch("[0-9a-f]{32}", token):
        raise RuntimeError("Для очистки нужен Zephium в Windows")
    try:
        completed = subprocess.run(
            zephium_automation_command(),
            env={
                **os.environ,
                "PAINTWATCH_KEEPER": token,
                "PAINTWATCH_CLOSE_MODE": "sweep",
                "PAINTWATCH_ZEPHIUM_EXE": str(zephium_executable()),
            },
            capture_output=True,
            timeout=109,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        parts = completed.stdout.split()
        if completed.returncode == 0 and parts and parts[0].isdigit():
            return int(parts[0]), [
                p.decode("ascii")
                for p in parts[1:]
                if re.fullmatch(rb"[0-9]{10}-[0-9a-f]{32}", p)
            ]
    except (subprocess.TimeoutExpired, OSError):
        pass
    raise RuntimeError(
        "Не удалось подтвердить очистку. Откройте боковую панель Zephium в проверочном окне и повторите"
    )


class ZephiumFinishedTabs:
    """Share one UI Automation process across batches while PaintWatch is running."""

    def __init__(self):
        import threading

        self.lock = threading.Lock()
        self.process = None

    def close_rows(self, markers):
        import subprocess
        import threading

        if sys.platform != "win32":
            raise RuntimeError(
                "Для закрытия проверочных вкладок нужен Zephium в Windows"
            )
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self._stop()
                self.process = subprocess.Popen(
                    zephium_automation_command(),
                    env={
                        **os.environ,
                        "PAINTWATCH_CLOSE_MODE": "finished",
                        "PAINTWATCH_ZEPHIUM_EXE": str(zephium_executable()),
                    },
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="ascii",
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            process = self.process
            timeout = threading.Timer(12, process.kill)
            timeout.start()
            try:
                process.stdin.write(" ".join(markers) + "\n")
                process.stdin.flush()
                answer = process.stdout.readline()
                if not answer:
                    raise OSError("Worker stopped")
                return sorted(set(answer.split()).intersection(markers))
            except OSError as error:
                self._stop()
                raise RuntimeError("Zephium не подтвердил закрытие вкладок") from error
            finally:
                timeout.cancel()
                timeout.join()

    def _stop(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.process = None

    def stop(self):
        with self.lock:
            self._stop()
