"""Standard cost from engineering norms (standard library only).

A norm says what it takes to make 1,000 units of a product:
    material_per_1000   amount of the raw material (in the material's own unit, usually kg) per 1,000 units
    scrap_pct           material lost on top of that (offcuts, setup, rejects)
    operations          [{operation_id, qty}] - what qty means depends on how the operation is charged:
                          hour     qty = machine / labour hours per 1,000 units       cost = rate x qty / 1000
                          kg       charged on the product's weight (coating, heat treatment by a subcontractor);
                                   qty is a multiplier, normally 1                    cost = rate x kg per unit x qty
                          per1000  a fixed amount per 1,000 units (packing, inspection); qty normally 1
    overhead_pct        factory overhead on material + operations

The standard cost per unit is material + operations + overhead. Material is valued at the raw material's
current cost (the moving average of what was paid). The approved norm freezes the standard cost at that
moment; the cost calculated today shows how far steel prices and rates have moved since.
"""

CHARGES = {"hour": "€/orë", "kg": "€/kg", "per1000": "€/1.000"}


def unit_weight_kg(product):
    """kg per one unit of the product, or None when unknown."""
    if product["unit"] == "kg":
        return 1.0
    if product["unit"] == "pcs" and product.get("kg_per_1000"):
        return product["kg_per_1000"] / 1000
    return None


def compute(norm, product, material, operations):
    """norm: dict as above; product / material: product rows (dicts); operations: {id: operation row}.
    Returns {lines, material, operations, overhead, total, problems} - amounts per ONE unit of the product."""
    problems, lines = [], []
    mat_cost = 0.0
    per = norm.get("material_per_1000")
    if material is not None and per:
        if material.get("unit_cost") is None:
            problems.append(f"Lënda e parë {material['sku']} nuk ka kosto")
        else:
            qty = per / 1000 * (1 + (norm.get("scrap_pct") or 0) / 100)
            mat_cost = qty * material["unit_cost"]
            lines.append({"kind": "material", "name": f"{material['sku']} {material['name']}",
                          "basis": f"{per:g} {material['unit']} / 1.000 + {norm.get('scrap_pct') or 0:g}% skrap",
                          "amount": mat_cost})
    elif material is None and per:
        problems.append("Lënda e parë nuk u gjet")
    ops_cost = 0.0
    for o in norm.get("operations") or []:
        op = operations.get(o.get("operation_id"))
        if not op:
            problems.append("Një operacion nuk ekziston më")
            continue
        qty = o.get("qty")
        qty = 1.0 if qty in (None, "") else float(qty)
        if op["charge"] == "hour":
            amount, basis = op["rate"] * qty / 1000, f"{qty:g} orë / 1.000 × {op['rate']:g} €/orë"
        elif op["charge"] == "kg":
            w = unit_weight_kg(product)
            if w is None:
                problems.append(f"{op['name']}: artikulli nuk ka peshë (pesha e 1.000 copëve)")
                continue
            amount, basis = op["rate"] * w * qty, f"{w * 1000:g} kg / 1.000 × {op['rate']:g} €/kg" + (f" × {qty:g}" if qty != 1 else "")
        else:
            amount, basis = op["rate"] * qty / 1000, f"{op['rate']:g} € / 1.000" + (f" × {qty:g}" if qty != 1 else "")
        ops_cost += amount
        lines.append({"kind": "operation", "name": op["name"], "basis": basis, "amount": amount})
    overhead = (mat_cost + ops_cost) * (norm.get("overhead_pct") or 0) / 100
    if overhead:
        lines.append({"kind": "overhead", "name": "Shpenzime të përgjithshme", "basis": f"{norm.get('overhead_pct'):g}%", "amount": overhead})
    total = mat_cost + ops_cost + overhead
    r6 = lambda v: round(v, 8)   # a bolt costs fractions of a cent: 8 decimals keep the price per 1,000 exact
    for line in lines:
        line["amount"] = r6(line["amount"])
    return {"lines": lines, "material": r6(mat_cost), "operations": r6(ops_cost), "overhead": r6(overhead),
            "total": r6(total) if total else None, "problems": problems}


def price_from_margin(cost, margin_pct, unit):
    """Selling price that gives `margin_pct` of the price as margin (price = cost / (1 - margin)),
    rounded to a clean figure: 4 decimals for pieces (priced per 1,000 in practice), 2 for kg / m."""
    if cost is None or not 0 <= margin_pct < 95:
        return None
    price = cost / (1 - margin_pct / 100)
    return round(price, 4 if unit == "pcs" else 2)


def margin_pct(price, cost):
    if not price or cost is None:
        return None
    return round((price - cost) / price * 100, 1)
