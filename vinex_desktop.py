"""Windows desktop launcher: the entry point of VinexStock.exe (built by .github/workflows/windows-exe.yml).

Double-click VinexStock.exe: the server starts in this console window and the browser opens the app.
The database (stock.db) and its backups live in the same folder as the .exe. Close the window to stop.

    VinexStock.exe              this PC only (http://localhost:5000)
    VinexStock.exe --lan        also phones / PCs on the factory network (http://<this-PC>:5000)
    VinexStock.exe --port 8080  another port
    VinexStock.exe --no-browser do not open the browser (e.g. when started by Windows at sign-in)

The VINEX_* environment variables of the README work too (VINEX_ADMIN_PASSWORD, VINEX_STOCK_DB, ...).
"""
import argparse
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser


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


def main():
    ap = argparse.ArgumentParser(prog="VinexStock", description="Vinex Stock on this PC")
    ap.add_argument("--lan", action="store_true", help="let other PCs and phones on the network open it")
    ap.add_argument("--port", type=int, default=int(os.environ.get("VINEX_PORT", "5000")))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    url = f"http://localhost:{args.port}"

    # already running (double-clicked twice): just open the browser
    if port_answers(args.port):
        print(f"Vinex Stock is already running: {url}")
        if not args.no_browser:
            webbrowser.open(url)
        time.sleep(2)
        return

    host = "0.0.0.0" if args.lan else os.environ.get("VINEX_HOST", "127.0.0.1")
    print("Vinex Stock - starting...", flush=True)
    import app as vinex                          # creates / upgrades stock.db next to the .exe
    print(f"Database: {vinex.DB_PATH}")
    print(f"Open:     {url}")
    if host != "127.0.0.1":
        print(f"Network:  http://{lan_address()}:{args.port}  (phones and PCs on the same network)")
    print("Keep this window open while the app is used. Close it to stop Vinex Stock.\n", flush=True)

    if not args.no_browser:
        def open_when_ready():
            for _ in range(60):
                if port_answers(args.port):
                    webbrowser.open(url)
                    return
                time.sleep(0.5)
        threading.Thread(target=open_when_ready, daemon=True).start()

    cert, key = os.environ.get("VINEX_TLS_CERT", "").strip(), os.environ.get("VINEX_TLS_KEY", "").strip()
    try:
        if cert and key:                         # https on the LAN: Flask's server can do TLS, waitress can't
            vinex.app.run(host=host, port=args.port, ssl_context=(cert, key))
        else:
            from waitress import serve
            serve(vinex.app, host=host, port=args.port, threads=8, ident="VinexStock")
    except OSError as e:
        print(f"\nCould not start on port {args.port}: {e}\nAnother program uses this port - try: VinexStock.exe --port 5050")
        input("Press Enter to close...")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as e:                       # keep the window open so the message can be read
        import traceback
        traceback.print_exc()
        input(f"\nVinex Stock stopped because of an error: {e}\nPress Enter to close...")
        sys.exit(1)
