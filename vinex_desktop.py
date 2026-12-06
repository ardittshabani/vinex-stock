"""Windows desktop app: the entry point of VinexStock.exe (built by .github/workflows/windows-exe.yml,
installed by installer/VinexStock.iss).

Start it from the Start menu or the desktop: the server starts in the background, the app opens in its own window
(Microsoft Edge in app mode: no address bar or tabs, its own taskbar icon), and an icon in the notification area
(by the clock) keeps it running for phones and other PCs after the window is closed. Right-click that icon for:
open, the address for phones, "phones and other PCs can connect", "start with Windows", the data folder, quit.

Where the data lives (stock.db and the backups folder):
    - next to the .exe when a stock.db is already there (the portable VinexStock.exe in e.g. C:\\VinexStock)
    - otherwise, for the installed app: %LOCALAPPDATA%\\VinexStock
    - VINEX_STOCK_DB overrides both.

    VinexStock.exe              start (or, when it already runs, just open the window)
    VinexStock.exe --lan        phones / PCs on the factory network can connect (also a tray menu option)
    VinexStock.exe --port 8080  another port
    VinexStock.exe --no-browser do not open the window (Windows sign-in start)
    VinexStock.exe --console    show the log in this console instead of vinex.log (troubleshooting)

The VINEX_* environment variables of the README work too (VINEX_ADMIN_PASSWORD, VINEX_STOCK_DB, ...).
"""
import argparse
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

APP = "VinexStock"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


# ---------------------------------------------------------------- where things are
def exe_dir():
    return os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))


def installed_location(path):
    """True for the installer's folders (per user or for all users), where the program files should not hold data."""
    p = os.path.normcase(os.path.abspath(path))
    roots = [os.environ.get(k, "") for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")]
    roots.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"))
    return any(r and (p + os.sep).startswith(os.path.normcase(os.path.abspath(r)) + os.sep) for r in roots)


def data_dir():
    """The folder for stock.db, backups, the log and the settings of this launcher."""
    if os.environ.get("VINEX_STOCK_DB"):
        return os.path.dirname(os.path.abspath(os.environ["VINEX_STOCK_DB"]))
    here = exe_dir()
    if os.path.exists(os.path.join(here, "stock.db")) or not installed_location(here):
        return here                                   # portable: data next to the .exe, as before
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP)


def load_config(folder):
    try:
        with open(os.path.join(folder, "desktop.json"), encoding="utf-8") as f:
            c = json.load(f)
            return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(folder, cfg):
    tmp = os.path.join(folder, "desktop.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, os.path.join(folder, "desktop.json"))


def edge_path():
    """msedge.exe (on every Windows 10 / 11), or None."""
    for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(k)
        if base:
            p = os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
            if os.path.exists(p):
                return p
    return shutil.which("msedge")


def window_command(edge, url, profile):
    """Edge in app mode: a window of its own (own taskbar icon, no tabs or address bar). Its own profile keeps the
    sign-in and lets the window open even while Edge is open with the user's tabs."""
    return [edge, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--window-size=1366,860", "--disable-features=Translate"]


def autostart_command(exe):
    return f'"{exe}" --no-browser'


# ---------------------------------------------------------------- small Windows helpers (no extra packages)
def message(text, title="Vinex Stock", error=False):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 if error else 0x40)
    else:
        print(f"{title}: {text}")


def get_autostart():
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False


def set_autostart(on):
    if sys.platform != "win32":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, autostart_command(sys.executable))
        else:
            try:
                winreg.DeleteValue(k, APP)
            except OSError:
                pass


def copy_to_clipboard(text):
    try:
        subprocess.run(["clip"], input=text.encode("utf-16"), check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        pass


# ---------------------------------------------------------------- the server
def port_answers(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def lan_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))     # no packet is sent; picks the network card used for the LAN
            return s.getsockname()[0]
    except OSError:
        return socket.gethostname()


class Log(io.TextIOBase):
    """stdout / stderr of the windowed exe: to vinex.log (kept under ~2 MB), and remembered for the first-admin message."""
    def __init__(self, path):
        if os.path.exists(path) and os.path.getsize(path) > 2_000_000:
            os.replace(path, path + ".1")
        self.f = open(path, "a", encoding="utf-8", buffering=1)
        self.seen = io.StringIO()

    def write(self, s):
        self.f.write(s)
        if self.seen.tell() < 20000:
            self.seen.write(s)
        return len(s)

    def flush(self):
        self.f.flush()


def first_admin(text):
    m = re.search(r"FIRST ADMIN ACCOUNT CREATED\s+username: (\S+)\s+password: (\S+)", text)
    return (m[1], m[2]) if m else None


class Desktop:
    def __init__(self, args):
        self.args = args
        self.folder = data_dir()
        os.makedirs(self.folder, exist_ok=True)
        self.cfg = load_config(self.folder)
        self.lan = args.lan or bool(self.cfg.get("lan"))
        self.port = args.port
        self.url = f"http://localhost:{self.port}"
        self.server = None
        self.icon = None
        self.told_tray = bool(self.cfg.get("told_tray"))

    # the app window
    def open_window(self):
        edge = edge_path()
        if edge:
            try:
                subprocess.Popen(window_command(edge, self.url, os.path.join(self.folder, "window")), close_fds=True)
                return
            except OSError:
                pass
        webbrowser.open(self.url)

    def open_when_ready(self):
        for _ in range(120):
            if port_answers(self.port):
                self.open_window()
                return
            time.sleep(0.25)

    def network_url(self):
        return f"http://{lan_address()}:{self.port}"

    # server
    def start_server(self):
        if not os.environ.get("VINEX_STOCK_DB"):
            os.environ["VINEX_STOCK_DB"] = os.path.join(self.folder, "stock.db")
        host = "0.0.0.0" if self.lan else os.environ.get("VINEX_HOST", "127.0.0.1")
        print(f"Vinex Stock - starting {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
        import app as vinex                          # creates / upgrades stock.db
        print(f"Database: {vinex.DB_PATH}\nOpen:     {self.url}", flush=True)
        if self.lan:
            print(f"Network:  {self.network_url()}  (phones and PCs on the same network)", flush=True)
        cert, key = os.environ.get("VINEX_TLS_CERT", "").strip(), os.environ.get("VINEX_TLS_KEY", "").strip()
        if cert and key:                             # https on the LAN: Flask's server can do TLS, waitress can't
            t = threading.Thread(target=lambda: vinex.app.run(host=host, port=self.port, ssl_context=(cert, key)), daemon=True)
            t.start()
            return
        from waitress.server import create_server
        self.server = create_server(vinex.app, host=host, port=self.port, threads=8, ident="VinexStock")
        threading.Thread(target=self.server.run, daemon=True).start()

    # tray
    def restart(self):
        """Start a fresh copy (the network setting is read at start) and quit this one."""
        if self.server:
            self.server.close()
        args = [a for a in sys.argv[1:] if a != "--lan"] + ["--no-browser"]
        exe = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
        subprocess.Popen(exe + args, close_fds=True)
        self.quit()

    def quit(self, *_):
        if self.icon:
            self.icon.stop()
        if self.server:
            try:
                self.server.close()
            except Exception:
                pass
        os._exit(0)

    def toggle_lan(self, *_):
        self.cfg["lan"] = not self.lan
        save_config(self.folder, self.cfg)
        if self.cfg["lan"]:
            message("Vinex Stock do të niset përsëri që telefonat dhe kompjuterët e tjerë në rrjet ta hapin.\n\n"
                    "Nëse Windows pyet për murin mbrojtës (firewall), zgjidhni Allow / Lejo për rrjetet private.")
        self.restart()

    def toggle_autostart(self, *_):
        set_autostart(not get_autostart())

    def copy_address(self, *_):
        copy_to_clipboard(self.network_url())
        self.notify(f"U kopjua: {self.network_url()}\nHapeni këtë adresë në telefon (në të njëjtin rrjet Wi-Fi).")

    def open_folder(self, *_):
        if sys.platform == "win32":
            os.startfile(self.folder)

    def notify(self, text):
        try:
            if self.icon:
                self.icon.notify(text, "Vinex Stock")
        except Exception:
            pass

    def run_tray(self):
        """Blocks until Quit. Returns False when there is no tray (then the caller keeps the server alive)."""
        try:
            import pystray
            from PIL import Image
        except Exception as e:
            print(f"[tray] not available: {e}", flush=True)
            return False
        res = getattr(sys, "_MEIPASS", exe_dir())
        try:
            img = Image.open(os.path.join(res, "static", "icons", "icon-192.png"))
        except OSError:
            img = Image.new("RGB", (64, 64), (30, 122, 76))
        Item, Menu = pystray.MenuItem, pystray.Menu
        menu = Menu(
            Item("Hap Vinex Stock", lambda *_: self.open_window(), default=True),
            Item(lambda _: f"Adresa për telefonat: {self.network_url()}" if self.lan else "Adresa për telefonat (aktivizoni rrjetin)",
                 self.copy_address, enabled=lambda _: self.lan),
            Item("Telefonat dhe PC-të e tjera mund të lidhen", self.toggle_lan, checked=lambda _: self.lan),
            Item("Nis me Windows", self.toggle_autostart, checked=lambda _: get_autostart()),
            Menu.SEPARATOR,
            Item("Hap dosjen e të dhënave", self.open_folder),
            Item("Mbyll Vinex Stock", self.quit),
        )
        self.icon = pystray.Icon(APP, img, "Vinex Stock", menu)

        def ready(icon):
            icon.visible = True
            if not self.told_tray:
                self.notify("Vinex Stock punon këtu, pranë orës. Mbyllja e dritares nuk e ndalon: "
                            "telefonat vazhdojnë të punojnë. Klikoni ikonën për ta hapur, klikun e djathtë për menynë.")
                self.cfg["told_tray"] = True
                save_config(self.folder, self.cfg)
        self.icon.run(setup=ready)
        return True


def main():
    ap = argparse.ArgumentParser(prog="VinexStock", description="Vinex Stock on this PC")
    ap.add_argument("--lan", action="store_true", help="let other PCs and phones on the network open it")
    ap.add_argument("--port", type=int, default=int(os.environ.get("VINEX_PORT", "5000")))
    ap.add_argument("--no-browser", action="store_true", help="do not open the window")
    ap.add_argument("--console", action="store_true", help="log to the console instead of vinex.log")
    ap.add_argument("--no-tray", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    d = Desktop(args)

    if port_answers(args.port):                  # already running (started again from the Start menu): open the window
        if not args.no_browser:
            d.open_window()
        return

    log = None
    if not args.console and (sys.stdout is None or getattr(sys, "frozen", False)):
        log = Log(os.path.join(d.folder, "vinex.log"))
        sys.stdout = sys.stderr = log
    try:
        for attempt in range(10):                # after "restart" the old copy may need a moment to free the port
            try:
                d.start_server()
                break
            except OSError:
                if attempt == 9 or port_answers(args.port):
                    raise
                time.sleep(0.5)
    except OSError as e:
        message(f"Vinex Stock nuk u nis në portën {args.port}: {e}\n\nNjë program tjetër e përdor këtë portë. "
                f"Provoni: VinexStock.exe --port 5050", error=True)
        sys.exit(1)
    admin = first_admin(log.seen.getvalue()) if log else None
    if admin:
        message(f"Llogaria e parë e administratorit u krijua.\n\nPërdoruesi: {admin[0]}\nFjalëkalimi: {admin[1]}\n\n"
                "Shkruajeni diku tani, hyni dhe ndryshojeni fjalëkalimin (menyja e përdoruesit → Ndrysho fjalëkalimin).")
    if not args.no_browser:
        threading.Thread(target=d.open_when_ready, daemon=True).start()
    if args.no_tray or not d.run_tray():
        print("Vinex Stock is running. Press Ctrl+C to stop.", flush=True)
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        import traceback
        traceback.print_exc()
        message(f"Vinex Stock u ndal nga një gabim:\n{e}\n\nShihni vinex.log në dosjen e të dhënave.", error=True)
        sys.exit(1)
