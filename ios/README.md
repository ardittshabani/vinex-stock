# Vinex Stock for iPhone and iPad

A native app around the Vinex Stock web app. The data stays on your server (Railway, or the factory PC with
`VinexStock.exe --lan`); the app connects to it.

What the app adds over Safari:

- **First start asks for the server address** (e.g. `192.168.1.20:5000` or `vinex-stock.up.railway.app`), checks it answers, and remembers it. Change it later in the account menu (*Ndrysho serverin*), on the sign-in page, or in the iPhone *Settings → Vinex Stock*.
- **Native barcode scanner** (Code 128 labels, EAN, QR, Data Matrix ...) with a torch button. It works on a plain `http` server on the factory network too; the camera in Safari needs `https`.
- **AirPrint** for labels, the catalogue and purchase orders.
- **Downloads** (CSV, Excel, backups) open the share sheet: save to Files, send by Mail, AirDrop.
- Stays signed in between starts; links to other websites open in Safari.

## Build it

`.github/workflows/ios.yml` builds the app on a Mac for the iPhone simulator on every change, runs it against a
demo server and keeps screenshots (*Actions → iOS app → artifacts*). That needs no Apple account.

## Put it on the phones

Apple only lets signed apps on a real iPhone. You need an **Apple Developer account** (99 USD a year;
for a company, enrol the company to get the D-U-N-S based account).

**On a Mac with Xcode:**

1. `brew install xcodegen`, then in this folder `xcodegen` and open `VinexStock.xcodeproj`.
2. *Signing & Capabilities*: choose your team. If `com.vinexfasteners.stock` is taken, change the bundle id.
3. Connect an iPhone and press Run to try it, or *Product → Archive → Distribute App*:
   - **TestFlight** (recommended for staff): upload, add the staff as testers in App Store Connect, they install the *TestFlight* app and then Vinex Stock. Builds last 90 days; upload a new one before that.
   - **App Store, unlisted**: the app passes Apple's review but is reachable only by its link.
   - **Apple Business Manager / custom app**: for company-managed iPhones.

Apple's review asks for a demo server address and login; give them a Railway demo with sample data
(`python seed_demo.py`).

**Without a Mac:** the CI Mac can sign and upload to TestFlight once the account exists and its signing
certificate, provisioning profile and an App Store Connect API key are added to the repository secrets. Ask for
that step when the account is ready.
