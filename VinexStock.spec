# PyInstaller recipe for VinexStock.exe - built on Windows by .github/workflows/windows-exe.yml:
#   pip install -r requirements.txt pyinstaller waitress pillow
#   pyinstaller VinexStock.spec      ->  dist/VinexStock.exe
# One file, with a console window (it shows the first admin password and the network address).
import sys

a = Analysis(
    ["vinex_desktop.py"],
    datas=[("static", "static")],
    hiddenimports=["waitress"],
    excludes=["tkinter", "gunicorn", "test_app"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="VinexStock",
    console=True,
    upx=False,
    icon="static/icons/icon-512.png" if sys.platform == "win32" else None,
    version="version_info.txt" if sys.platform == "win32" else None,
)
