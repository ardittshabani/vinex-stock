# Vinex Fasteners – Stock Management

Web app for tracking stock of fasteners and raw material. Use it on a PC, or host it (Railway) and open it from a phone.

## Run it on a Windows PC

### Easiest: the Windows app (no Python needed)

1. Download **VinexStock-Setup.exe** from the newest release: *Releases* on the GitHub page of this repository (`releases/latest/download/VinexStock-Setup.exe`). Every merge into `main` builds it on Windows and checks that it installs, starts and uninstalls.
2. Double-click it. Windows may show *"Windows protected your PC"* because the file is not signed: click **More info → Run anyway** (once). No administrator rights are needed. Options in the installer: a desktop icon, *start with Windows*, and *phones and other PCs on the factory network can open it*.
3. Open **Vinex Stock** from the Start menu or the desktop. The app opens in **its own window** (Microsoft Edge in app mode, which every Windows 10 / 11 has: no tabs or address bar, its own taskbar icon). On the very first start a message shows the admin username and password: write them down, sign in and change the password.
4. A **Vinex Stock icon by the clock** (notification area) keeps the app running after the window is closed, so phones keep working. Click it to open the window again; right-click it for:
   - **Adresa për telefonat** – copies the address phones open, e.g. `http://192.168.1.20:5000`
   - **Telefonat dhe PC-të e tjera mund të lidhen** – on / off (the app restarts; allow it when the Windows firewall asks)
   - **Nis me Windows** – start in the background when Windows starts
   - **Hap dosjen e të dhënave** – where `stock.db`, `backups` and `vinex.log` are
   - **Mbyll Vinex Stock** – stops it (phones then cannot connect)
5. Data lives in `%LOCALAPPDATA%\VinexStock` (stock.db, backups, the log). **Updating:** run the newer Setup; the data stays. Uninstalling (Settings → Apps) keeps the data too.

Starting it again from the Start menu while it runs just opens the window. Options for a shortcut's *Target*: `--port 5050`, `--lan`, `--no-browser`.

**Portable version:** `VinexStock.exe` from the same release runs without installing: put it in a folder, e.g. `C:\VinexStock`, and double-click it; the data is kept **next to the .exe**. Moving from the portable version to the installed app: close both, copy `stock.db` (and `backups`) from the portable folder into `%LOCALAPPDATA%\VinexStock`, then start the installed app.

### With Python (run.bat)

1. Install Python 3.10+ from python.org (tick "Add Python to PATH").
2. Double-click `run.bat`. It installs Flask, opens http://localhost:5000 and keeps a console window open.
3. **First sign-in:** on the very first start the console prints a box with the admin username (`admin`) and a random password. Sign in with it, then use **Password** (top right) to set your own.
   To choose the password yourself, set `VINEX_ADMIN_PASSWORD` before the first start (`set VINEX_ADMIN_PASSWORD=your-password` in the console, then `python app.py`).
4. Optional: `python seed_demo.py` loads sample products and movements. Delete `stock.db` to start clean.

Other devices on the same Wi-Fi/LAN: start with `set VINEX_HOST=0.0.0.0` and open `http://<this-PC-address>:5000`. Everyone needs a login, but the connection is plain HTTP – fine inside the factory network, not over the internet.

**HTTPS on the factory network** (phone cameras only scan on https): the simplest way is [Tailscale](https://tailscale.com) (free for small teams). Install it on the PC and on the phones, turn on HTTPS in the Tailscale admin page, then run `tailscale serve --bg 5000` on the PC. Phones open `https://<pc-name>.<tailnet>.ts.net` with a valid certificate. Alternatively set `VINEX_TLS_CERT` and `VINEX_TLS_KEY` to a certificate and key the phones trust.

## iPhone / iPad app

`ios/` holds a native iOS app around the web app: it remembers the server address, scans barcodes with the camera (also on a plain-http server on the factory network), prints with AirPrint and saves downloads through the share sheet. GitHub builds it and runs it in the iPhone simulator on every change. Installing it on real iPhones needs an Apple Developer account; see `ios/README.md`. Without the app, Safari → Share → *Add to Home Screen* on an https address installs the web app too.

## Run it on Railway

1. Connect the GitHub repo to a Railway service. The `Procfile` starts it with gunicorn.
2. **Add a Volume** to the service and mount it at `/data`. Without a volume the database is wiped on every redeploy.
3. Set these **Variables**:

   | Variable | Value |
   |---|---|
   | `VINEX_STOCK_DB` | `/data/stock.db` |
   | `VINEX_ADMIN_PASSWORD` | a strong password for the first admin (used only when there are no users yet) |
   | `VINEX_ADMIN_USER` | optional, default `admin` |

   If you don't set `VINEX_ADMIN_PASSWORD`, a random one is printed once in the deploy log.
4. Keep **one instance** (SQLite is a single file).
5. Optional: set the health-check path to `/healthz`.
6. Backups run by themselves once a day into `/data/backups` (on the volume). Optional variables: `VINEX_BACKUP_HOURS` (default `24`, `0` turns it off), `VINEX_BACKUP_KEEP` (default `14`), `VINEX_BACKUP_DIR`.
7. **Off-site copy (recommended)** – create a bucket at Cloudflare R2 (free up to 10 GB) or Backblaze B2 with an access key, then set `VINEX_BACKUP_S3_URL` (bucket address, e.g. `https://<account-id>.r2.cloudflarestorage.com/vinex-backups`), `VINEX_BACKUP_S3_KEY`, `VINEX_BACKUP_S3_SECRET` and, for B2 / AWS, `VINEX_BACKUP_S3_REGION`. Every backup is then uploaded there too; add a lifecycle rule on the bucket to delete copies after e.g. 90 days.
8. **Alerts (optional)** – email: `VINEX_SMTP_HOST`, `VINEX_SMTP_PORT` (587 or 465), `VINEX_SMTP_USER`, `VINEX_SMTP_PASSWORD`, `VINEX_SMTP_FROM`, `VINEX_ALERT_EMAILS` (comma separated). Telegram: create a bot with @BotFather, then `VINEX_TELEGRAM_TOKEN` and `VINEX_TELEGRAM_CHAT`. What is sent, and when, is set in *Cilësimet*.
9. **Error tracking (optional)** – `SENTRY_DSN`, with `sentry-sdk[flask]` added to `requirements.txt`. `railway.json` already makes Railway check `/healthz` after every deploy and restart the app if it crashes.

Locked out? Set `VINEX_ADMIN_PASSWORD` to a new password and `VINEX_ADMIN_RESET=1`, redeploy, sign in, then **remove `VINEX_ADMIN_RESET`**.

## Users and roles

Admins manage users in the **Users** tab.

| Role | Can do |
|---|---|
| `admin` | everything: products, locations, CSV imports, suppliers, purchase orders, users, backups |
| `staff` | view everything, book movements (receive / issue / transfer / stocktake), receive goods against purchase orders |
| `engineer` | view everything; propose engineering norms (standard cost) and selling prices, which an admin approves; write routings, inspection plans and complaints; cannot book stock |
| `viewer` | read-only |

Every movement records the signed-in user. Passwords are hashed; 5 wrong attempts lock that user from that address for 5 minutes; changing or resetting a password signs out that user's other sessions; sessions last 7 days.

## What it does

- **Products** – SKU, name, category, spec, unit, minimum stock, unit cost, unit (kg, the default, or pcs counted in whole numbers; with the weight of 1,000 pieces every table shows both units), optional barcode / QR value, optional Prodata code.
- **Locations** – warehouse zones, raw-material store, packing area, racks/bins.
- **Movements** – Receive, Issue, Transfer, Stocktake (enter the counted quantity; the app books the difference), with lot / heat number and reference.
- **Safety checks** – cannot issue more than is on hand (per location and per lot); transfers are all-or-nothing; two people saving at once can't both take the last box.
- **Barcode / QR scanning** – scan with the phone camera (needs an https address) to fill a product in a movement, or to find it on the Stock page. Matches barcode first, then SKU, then Prodata code.
- **Delete a product** (admin) – Products → Edit → Delete. A product with no movements is removed straight away. If it has movements you are asked a second time, and deleting it then also permanently deletes its movements and stocktake counts. A product that is the raw material of another product can't be deleted until that link is cleared. To keep the history, untick *Active* instead.
- **Reverse a movement** (admin) – books an opposite entry instead of deleting; both legs of a transfer are reversed, and it is refused if it would make stock negative.
- **Insights** (data science, from the movement history) – demand per day with a 4-week trend, days of stock left and expected stock-out date, reorder point with safety stock (95% service level, adjustable supplier lead time), suggested order quantity, 30-day forecast (exponential smoothing), ABC (usage value) and XYZ (demand variability) classes, slow-moving stock, unusual movements (outlier issues, large stocktake losses), and raw material needed: link a finished product to its wire rod with the kg per 1,000 pcs (Products → Edit → Made from, or the `material_sku` / `material_per_1000` CSV columns) and Insights shows how much material production needs now and per 30 days, how long it lasts, and what to order. A second view, *Value and turnover*, shows stock value by month and category, inventory turnover and days of inventory per category and product (CSV download). The **Analytics** section adds an overview with period comparison, a product deep-dive with forecast, warehouse activity and stocktake accuracy (`analytics.py`, endpoints under `/api/analytics/`). See `ROADMAP.md` for what comes next. Downloadable as CSV. Logic in `insights.py`, standard library only.
- **Standard cost and prices** (menu *Kostot*) – the admin keeps the production operations and their rates (per machine hour, per kg such as zinc plating or heat treatment, per 1,000 such as packing). Engineers write the norm of each product: raw material per 1,000 units, scrap %, operations with hours per 1,000, overhead %, weight. The cost is calculated live while they type, and the norm goes to an admin for approval; only approved norms set the product's **standard cost** (and its raw-material link for the forecast). The page compares the standard with the **real cost** (average purchase price) and with the same norm valued at **today's** steel price and rates, and flags differences over the tolerance (default 10%). Selling prices are proposed from a margin (price = cost ÷ (1 − margin)), approved by an admin, and exported as a price list (pieces priced per 1,000). Every proposal and decision is in the change log.
- **Learned forecasts (ML)** – *Analitika → Parashikimi (ML)*, standard library only (`ml.py`):
  - for every product, 7 forecasting methods (8-week average, exponential smoothing slow / fast, Holt with damped trend, Croston and TSB for intermittent demand, same weeks last year when there is a real yearly pattern) are tested on the product's own history: at 12 past weeks each forecasts the next 4 weeks unseen, and the one with the smallest error is used (a simpler one wins near-ties). The page shows each product's accuracy, its demand pattern (smooth, erratic, intermittent, lumpy), the next 4 weeks with a likely range, and a chart of history and forecast.
  - the reorder advice uses that forecast and its measured error for safety stock (switch in *Cilësimet*); products with under 20 weeks of history keep the plain average. Safety stock also covers how much the supplier's delivery time varies (from 3 full deliveries on).
  - booking a quantity far above what the product usually sees (learned from the last year) asks "is this right?" before saving.
  - customers who are late for their next order, judged by each customer's own order rhythm, are listed on the ML and Klientët pages.
- **Export or print the catalogue** – Products → *Eksporto / Printo*: filter by category, text or inactive items, then
  - **Print / PDF**: a catalogue grouped by category with the columns you choose (spec, unit, weight, minimum, stock on hand and where, cost, selling price, barcode text and scannable Code 128 barcodes); save it as PDF from the print window.
  - **Excel (.xlsx)**: every field in a real Excel file (opens correctly whatever Excel's language or separator settings).
  - **CSV**: the same columns as the product import, so the list can be edited in Excel and imported back.
- **Barcode scanners** – any USB or Bluetooth scanner works: it types like a keyboard. Scan anywhere on the page (not inside a field) and the product opens; an unknown code offers an admin a new product with that barcode filled in. In the movement form, scan into the product field. Phone cameras scan too (needs https).
- **Pack sizes** – a product can have pack sizes (box of 500, bag of 100, pallet of 40,000), each with its own barcode, set in the product form. Scanning a pack barcode in the movement form fills the product and adds the whole pack to the quantity; scanning again, or tapping *+ Kuti 500* under the quantity, adds another (3 boxes and a pallet = 41,500). A pack barcode cannot be a product's barcode or another pack's. Pack labels (with the pack's barcode, or `VXK<pack>`) print from the product's stock window, and *Etiketa kutie* on a lot prints box labels with the lot (`VXK<pack>-<lot>`): scanning one fills product, lot and the pack quantity.
- **Labels** – print labels for products (the code is the product's barcode, else the SKU), lots / heat numbers and locations, as a **Code 128 barcode** (default, read by every scanner) or a QR code, on A4 sheets (3 × 8, 70 × 37 mm) or a label printer (100 × 50 or 57 × 32 mm). Lot and location labels use short codes (`VXL<product>-<lot>`, `VXP<location>`) so the barcode fits small labels; scanning a lot label fills product and lot, a location label picks the location. A code with letters Code 128 cannot hold (e.g. ë) is printed as QR.
- **Cost of goods received** – a receipt can carry the price paid (purchase-order receipts always do). The product's cost becomes a moving weighted average, every change is kept, and stock value by month uses the cost of that month.
- **Oldest lot first** – issuing and transferring suggest the oldest lot at that location and warn when a newer one is picked. Pieces can be counted by weighing (kg on the scale ÷ weight of 1,000 pieces).
- **Customers** – an issue can name the customer (new ones are added as you type). *Analytics → Klientët* shows demand per customer against the previous period and flags customers who take 30% or more less.
- **Stocktake control** – a count plan from the ABC classes (A every 30 days, B 90, C 180, others yearly); optional blind counts; staff counts that lose more than a set value or % wait for an admin's approval (*Plani i numërimit*).
- **Count differences with a reason** – when a count differs from the system the form asks why: damage / scrap, wrong item, a receipt, issue or transfer that was never booked, an earlier count error, loss, or other. The reason goes on the count and into the movement note; a count waiting for approval keeps it and the admin confirms or corrects it when approving. Blind counts can say why if the counter knows, or after saving (*Shpjego*). *Saktësia e inventarizimit* shows the value lost and found per reason and lists differences still unexplained; an admin (or the person who counted, within 7 days) explains them there.
- **Reserved stock** – confirmed and partly delivered customer orders reserve what they still have to deliver. The stock list shows reserved and free quantities per item; a manual issue that would leave less than the open orders need asks first (*Të nxirret gjithsesi?*), and *Sot* lists items whose open orders need more than is in stock.
- **Traceability** – click any lot to see where it came from (supplier, order), where it went (customers) and what is left where, across all products with that lot / heat number; attach mill certificates (EN 10204 3.1, PDF or photo).
- **Alerts and weekly report** – by email and/or Telegram: products that newly fell below minimum, late purchase orders, large stocktake losses, pending approvals, a missing or failed backup, server errors; a Monday summary for management.
- **Change log** (admin) – who changed products, prices, users, locations, suppliers, orders, settings and certificates.
- **Prodata bridge** – until the API is connected, *Cilësimet* exports the movements not yet entered in Prodata and marks them entered.
- **Purchase orders** (*Blerjet*) – suppliers with contact details and their usual lead time; purchase orders numbered `PO-2026-0001`, built by hand or in one click from the reorder advice (*Nga këshillat e riporositjes*). Draft → sent → partly received → received; an order that will not be completed can be closed, one with nothing received cancelled. Staff receive goods against the order (quantity that really arrived, lot / heat number, delivery note), which books normal receipts with the PO number as reference; reversing such a receipt reopens the order. Quantities still on order show on the Stock list and are counted by the reorder advice, so an item is not suggested twice. The supplier page shows the lead time each supplier really delivers in. Orders print for sending to the supplier.
- **No double bookings** – every save carries a one-time id; a double tap or a retry after a dropped connection is booked once. Save buttons are locked while saving.
- **Backups** (admin, *Kopjet rezervë*) – automatic daily copy of the whole database (kept 14), *Back up now*, and download of any copy or of the live database. The copies sit on the same disk as the database, so download one every week and keep it elsewhere. Restore: stop the app, put the backup (unzipped) in place of `stock.db`, delete `stock.db-wal` / `stock.db-shm`, start the app.
- **Routings and machine load** (*Prodhimi → Proceset dhe kapaciteti*) – an engineer or admin lists the steps that make a product, in order: the operation (its rate comes from *Operacionet dhe tarifat*), the machine, the setup time in minutes and how many units it makes per hour. The page shows the cost of each step per 1,000 (setup spread over the usual order size) and compares the total with the approved norm; *Ruaj dhe dërgo te norma* carries the hours per 1,000 into a norm proposal, approved as usual. The admin adds the machines with the hours they work in a week. Production orders get a due date; each open order's hours (setup + quantity ÷ units per hour) fall in the week of its due date (no date or past due: this week), and the page shows the load of every machine for the next 4–12 weeks, red above 100%. The admin levels it by moving due dates in the same page. Overloaded machines and products in production without a routing appear in *Sot*; the production order shows its steps and hours.
- **Customer complaints** (*Prodhimi → Ankesat e klientëve*) – an engineer or admin records a complaint against the lot (also straight from the lot trace: *Ankesë*), optionally blocking what is left of it. The complaint shows how far the problem reaches: which other customers received the lot, what is still in stock, the steel heat it was made from and who supplied it, and other lots made from the same heat. The warehouse books goods the customer sends back (they come in under the lot, which stays blocked). The 8D steps are filled in on the complaint; it closes only with a root cause (D4) and corrective action (D5), or is rejected with the reason (D8). The 8D report prints for the customer. Overdue complaints appear in *Sot*. *Cilësia* rates suppliers over the last 12 months: purchase orders on time, incoming inspections passed, and complaints traced to their material (A / B / C).
- **Subcontracting** (*Prodhimi → Kooperantët*) – when lots leave for zinc plating or heat treatment, the warehouse records them from the phone: subcontractor (from *Furnitorët*), process, expected return, price per kg, the lots and their weight (worked out from the weight per 1,000 pieces). The goods stay in our stock at a location for that subcontractor. When they come back, the warehouse enters the quantity and the weight on the scale; a difference beyond the tolerance (2 % by default, *Cilësimet*) is flagged. Goods can come back as another product – black bolt → zinc-plated bolt – under the same lot, at the sent cost plus the processing price; the lot trace and the EN 10204 certificate show the process and still reach the steel heat. An admin closes an order (what never came back is written off) or cancels one sent by mistake (the goods move back). Late and open returns appear in *Sot*.
- **Lot quality** (*Prodhimi → Cilësia*) – an engineer or admin sets what is checked on each product (thread diameter, hardness HRC, zinc layer µm, visual …) with its tolerances. Anyone in the warehouse records an inspection of a lot from the phone (incoming, in process or final); values out of tolerance turn red and a failed inspection puts the lot **on hold**. A held lot cannot be issued, delivered or used in production (it can still be moved to a quarantine shelf); the oldest-lot suggestions skip it. An engineer or admin then releases it (e.g. a concession the customer accepted) or **rejects** it – a rejected lot can only be scrapped or sent back. Optional (*Cilësimet*): new lots of products with an inspection plan wait on hold until they pass. Every delivery note prints an **EN 10204 inspection certificate** with the measured values per lot and the steel heats it was made from – type 3.1 when every lot has measured results, otherwise 2.2. Held lots appear in *Sot*.
- **Sales orders and delivery notes** (*Shitjet*) – an admin takes the customer's order (`SO-2026-0001`: customer, their order number, products, price – pieces priced per 1,000 – VAT 18 / 8 / 0 %, the customer's own part code, delivery date). Prices come from the approved price list. Stock still promised to other open orders shows as reserved. The warehouse delivers from the phone: the oldest lots are pre-filled, they change what is really loaded, add the truck plate, and the app books the issues and creates a numbered delivery note (*Fletëdërgesë* `DN-2026-0001`) with lots, weight, company and customer NUI / VAT numbers, ready to print and sign. What is not delivered stays open; reversing a delivery reopens the order. Invoicing, VAT books and fiscalization stay in **Pro-Data**: *Fletëdërgesat → Pa faturë, për Pro-Data (CSV)* exports the delivered lines with prices and VAT; after invoicing there, mark them as invoiced with the invoice number. Company details and the default VAT are in *Cilësimet*; customer NUI, VAT number and address in *Analitika → Klientët → Ndrysho*.
- **Production orders** (*Prodhimi → Urdhrat e prodhimit*) – an admin plans an order (`PR-2026-0001`: product, quantity); the raw material it needs comes from the approved norm including scrap. Staff start it on the phone: the oldest heats of wire rod are pre-filled up to the norm, they correct what was really taken, and it is booked out against the order. Finishing books the finished pieces in with their lot (the order number by default) and cost (standard cost, else the material used). Each order shows the chain *heat → order → finished lot*, material used against the norm and the yield; lot traceability now follows a finished lot back to the heats it was made from and a heat forward into the orders that used it.
- **Sot (today)** – the home page starts with what needs doing now, per role: orders to start or finish, late purchase orders, counts due, approvals waiting, items out or below minimum, customers late for an order; engineers see rejected norms and products without a norm. Each line opens the page already filtered.
- **Undo** – after saving a receipt, issue, transfer or count, the confirmation offers *Zhbëj* for a short time; the person who booked it can undo it within 2 minutes (an opposite entry is booked, as with a reversal).
- **Scanning and phones** – a scan gives a tone, a buzz where the phone can and a green or red flash, so it can be heard and felt in a noisy hall; every button and field is at least 44 px tall on phones for gloved hands. Text contrast and form labels meet WCAG AA.
- **Dashboard** – low / out of stock, stock value, 14-day activity chart, recent movements, reorder list (CSV download). **Stock** view with sortable columns, per-location and per-lot detail, per-product history. Tables become cards on phones.
- **CSV** – import products (columns include `barcode`), import opening stock (go-live), export stock, movements and the reorder list.

Quantities are never edited directly: each is the sum of an append-only movement ledger, so every number traces back to who did what and when.

## Files

| File | Purpose |
|---|---|
| `app.py` | Flask server, API, SQLite database |
| `auth.py` | Login, roles, user management |
| `backup.py` | Automatic and manual database backups, off-site upload |
| `notify.py` | Email / Telegram alerts and the weekly report |
| `migrations.py` | Numbered database migrations |
| `xlsx.py` | Minimal Excel (.xlsx) writer, standard library only |
| `ml.py` | Learned forecasts, demand patterns, unusual quantities, customer order rhythm |
| `costing.py` | Standard cost from engineering norms, prices from margin |
| `railway.json` | Railway health check and restart policy |
| `static/index.html` | The whole UI (no build step), works on phone screens |
| `insights.py` | Analytics behind the Insights page |
| `prodata.py` | Placeholder for the Prodata integration |
| `seed_demo.py` | Demo data |
| `test_app.py` | `python -m unittest test_app -v` |
| `Procfile` | Start command for Railway |
| `vinex_desktop.py` | The Windows app: starts the server, opens the app window, tray icon menu |
| `VinexStock.spec`, `installer/` | PyInstaller recipe for VinexStock.exe; Inno Setup script and icon for VinexStock-Setup.exe |
| `static/vendor/` | html5-qrcode (Apache-2.0) for scanning, loaded only when you tap Scan; qrcode-generator (MIT) and JsBarcode Code 128 (MIT) for labels; IBM Plex Sans (OFL) |

## Language

The interface, server messages and CSV exports are in Albanian. Dates are shown as "26 nën 2026", numbers as 12.791,50 and amounts as 38.816,15 €.

## Install as an app

Open the site in Chrome or Edge and click the install icon in the address bar (or menu → *Install Vinex Stock*). It then runs in its own window with its own icon, and has shortcuts to Stock and Insights. On iPhone: Share → *Add to Home Screen*; on Android: menu → *Install app*. Stock data is never cached on the device; it always comes live from the server.

## Prodata

Not connected yet; the app works fully without it. Movements carry a `prodata_synced` flag and products a `prodata_code`, so the sync can be added in `prodata.py` once the Prodata API documentation is available. Note: a cloud-hosted app can only reach Prodata if Prodata's API is reachable from the internet.

## Database upgrades

The database records which version it is at. On start-up the app runs any newer numbered migrations (`MIGRATIONS` in `app.py`, mechanism in `migrations.py`) in order, each in its own transaction, after taking a backup. If one fails, it is rolled back and the app does not start: the log names the migration and the backup, so the old version can be put back or the problem fixed. Databases from before numbered migrations upgrade the same way. To change the database, append a migration with the next number; never edit or renumber one that has been released.

## Automatic checks

Every pull request runs the API tests on Linux and Windows and a browser smoke test (`tests/e2e/smoke.cjs`) in GitHub Actions (`.github/workflows/ci.yml`). Run them locally with `python -m unittest test_app` and, after `npm install playwright && npx playwright install chromium`, `node tests/e2e/smoke.cjs`.

## Good to know

- **Keep an off-site copy**: the app backs itself up daily, but on the same disk. Download a backup weekly from *Kopjet rezervë*.
- Prices are shown in €.
- Cookies are marked secure automatically on Railway; for other HTTPS hosts set `VINEX_COOKIE_SECURE=1` and `VINEX_BEHIND_PROXY=1`.
