# Roadmap: data analytics and data science

Built one at a time. Each item lands on the Insights page unless noted.

## Done
- [x] Demand per day with 4-week trend, days of stock left, expected stock-out date
- [x] Reorder point with safety stock (95% service level), suggested order quantity
- [x] 30-day forecast (exponential smoothing), ABC / XYZ classes
- [x] Slow-moving stock, unusual movements
- [x] **Stock value over time and inventory turnover**: monthly stock value by category; turnover and days of inventory per product and category
- [x] **Raw material forecast**: link finished products to their wire rod (kg per 1,000 pcs) and see the material needed for production now and per 30 days, how long it lasts, and what to order

- [x] **Analytics module** (menu group *Analytics*, shared period / category / location filters, CSV on every page):
  - Overview: issued, received and movements compared with the previous period, weekly value chart, top products and categories, alerts
  - Product analysis: stock level over time, weekly use with a 12-week forecast and likely range (Holt), weekday and monthly patterns, references, lots, people
  - Warehouse activity: weekday x hour heatmap, lines per day, by person, by location
  - Stocktake accuracy: every count recorded (also matching ones), accuracy %, value lost and found by location, person and product

- [x] **Purchase orders and suppliers**: orders from the reorder advice, receiving against the order, on-order quantities in the advice, real supplier lead time
- [x] **Daily backups** and no double bookings from phones
- [x] Receipt costs (moving average, cost history), supplier lead time in the advice, customers and demand per customer, weekly report and alerts, lot traceability with certificates, count plan and approvals, labels, USB scanners, change log

- [x] **ML module**: forecast method chosen per product by backtesting (incl. Croston / TSB for intermittent demand), demand patterns, unusual-quantity warning at booking, customer order rhythm, supplier lead-time spread in safety stock

- [x] **Production orders and heat traceability**: material taken per heat (oldest first), finished lot linked to its heats, yield against the norm
- [x] **UX**: role-based *Sot* list on the home page, undo after booking, scan sound/buzz/flash, 44 px phone targets, WCAG AA contrast and labels

- [x] **Sales orders and delivery notes** (Kosovo): orders with VAT and customer part codes, reserved stock, lot-by-lot delivery from the phone, printed fletëdërgesë, CSV of uninvoiced deliveries for Pro-Data
- [x] **Pack sizes with their own barcodes**: box / bag / pallet per product, one scan adds the whole pack to the movement, + pack buttons, pack and box-with-lot labels
- [x] **Routings and machine load**: ordered steps per product (operation, machine, setup minutes, units per hour), cost per operation, hours per 1,000 handed to the norm; work centers with weekly hours, load by week from open production orders with due dates, overload in *Sot*
- [x] **Customer complaints (8D)** linked to lots: reach of the problem (other customers, stock, heats, sibling lots, steel supplier), lot hold, returned goods, printable 8D report; **supplier ratings** from on-time orders, incoming inspections and complaints
- [x] **Subcontracting**: lots sent to the plater / heat treater stay ours at their location, come back as the same or a plated product under the same lot, weight check, processing cost added, losses written off; trace and certificate show the step
- [x] **Lot quality**: inspection plans per product, measured inspections, lot hold / release / reject enforced on every issue, optional hold of new lots until inspected, EN 10204 2.2 / 3.1 certificate per delivery
- [x] **Count differences with a reason** (damage, wrong item, not booked, ...) on counts, approvals and stocktake analytics; **stock reserved by customer orders** shown as free / reserved, checked on manual issues, shortages in *Sot*

## Next
- [ ] **Pro-Data link**: send delivered lines straight to Pro-Data for invoicing once its API / import format is known (today: CSV)
- [ ] **Seasonal forecast**: add yearly seasonality (Holt-Winters) once there are two years of history
- [ ] **Products used together**: which items are issued on the same reference (bolt + nut + washer kits)

## Later (needs more data or other systems)
- [ ] Production link: book finished goods from machine data (MQTT / InfluxDB), planned vs actual output
- [ ] Customer orders from Prodata (customers and their demand are already tracked from issues)
- [ ] Price and margin analysis: steel cost per kg vs selling price per product (Prodata)
- [ ] Optimal minimum / maximum levels by simulation (holding cost vs stock-out cost)
