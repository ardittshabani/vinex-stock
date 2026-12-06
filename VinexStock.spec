# PyInstaller recipe for VinexStock.exe - built on Windows by .github/workflows/windows-exe.yml:
#   pip install -r requirements.txt pyinstaller waitress pillow pystray
#   pyinstaller VinexStock.spec      ->  dist/VinexStock.exe
# One file, no console window: the app opens in its own window, runs on in the notification area (tray),
# and writes its log to vinex.log in the data folder. installer/VinexStock.iss wraps it in a Setup program.
import sys

a = Analysis(
    ["vinex_desktop.py"],
    datas=[("static", "static")],
    hiddenimports=["waitress", "pystray._win32"] if sys.platform == "win32" else ["waitress"],
    excludes=["tkinter", "gunicorn", "test_app"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="VinexStock",
    console=False,
    upx=False,
    icon="installer/vinex.ico" if sys.platform == "win32" else None,
    version="version_info.txt" if sys.platform == "win32" else None,
)
