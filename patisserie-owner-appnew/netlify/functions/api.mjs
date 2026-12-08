import { getStore } from "@netlify/blobs";

const DEFAULT_SETTINGS = {
  shop_name: "Crumb & Cream",
  currency: "₹",
  low_stock_threshold: "4",
  daily_target_revenue: "8500",
  language: "en",
  theme: "light",
};

// Netlify servers run in UTC, so all "today" / hour-of-day logic is done in the shop's timezone.
const SHOP_TZ = (typeof Netlify !== "undefined" && Netlify.env.get("APP_TIMEZONE")) || "Asia/Kolkata";
const tzFormatter = new Intl.DateTimeFormat("en-CA", {
  timeZone: SHOP_TZ,
  hourCycle: "h23",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

function tzParts(date) {
  const o = {};
  for (const p of tzFormatter.formatToParts(date)) if (p.type !== "literal") o[p.type] = parseInt(p.value, 10);
  return o;
}

function getSupabaseConfig() {
  const url = (Netlify.env.get("SUPABASE_URL") || "").trim().replace(/\/$/, "");
  const key = (Netlify.env.get("SUPABASE_SERVICE_ROLE_KEY") || Netlify.env.get("SUPABASE_ANON_KEY") || "").trim();
  const bucket = (Netlify.env.get("SUPABASE_STORAGE_BUCKET") || "cakes-images").trim() || "cakes-images";
  return { url, key, bucket, enabled: Boolean(url && key) };
}

async function sbFetch(cfg, path, opts = {}) {
  const res = await fetch(`${cfg.url}${path}`, {
    ...opts,
    headers: {
      apikey: cfg.key,
      Authorization: `Bearer ${cfg.key}`,
      Accept: "application/json",
      ...(opts.body && !(opts.body instanceof ArrayBuffer || opts.body instanceof Uint8Array) ? { "Content-Type": "application/json" } : {}),
      ...(opts.headers || {}),
    },
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Supabase error (${res.status}): ${text.slice(0, 180)}`);
  }
  const text = await res.text();
  return text ? JSON.parse(text) : null;
}

async function loadState() {
  const sb = getSupabaseConfig();
  if (sb.enabled) {
    const cakes = (await sbFetch(sb, "/rest/v1/cakes?select=*&order=created_at.desc,name.asc")) || [];
    const sales = (await sbFetch(sb, "/rest/v1/sales?select=*&order=sold_at.desc")) || [];
    const settingsRows = (await sbFetch(sb, "/rest/v1/shop_settings?select=*")) || [];
    const settings = { ...DEFAULT_SETTINGS };
    for (const r of settingsRows) settings[r.key] = r.value;
    return {
      mode: "supabase",
      sb,
      data: {
        cakes: cakes.map((c) => ({ ...c, selling_price: Number(c.selling_price), cost_price: Number(c.cost_price), stock_qty: Number(c.stock_qty) })),
        sales: sales.map((s) => ({ ...s, quantity: Number(s.quantity), unit_price: Number(s.unit_price), unit_cost: Number(s.unit_cost) })),
        settings,
      },
    };
  }

  // Data lives in Netlify Blobs and is only ever changed by user actions (never auto-reset or re-seeded).
  const store = getStore("patisserie-ledger");
  let data = await store.get("ledger", { type: "json" });
  if (!data || !Array.isArray(data.cakes)) {
    data = { cakes: [], sales: [], settings: { ...DEFAULT_SETTINGS } };
  }
  data.sales = Array.isArray(data.sales) ? data.sales : [];
  data.settings = { ...DEFAULT_SETTINGS, ...(data.settings || {}) };
  return { mode: "netlify_blobs", store, data };
}

function dayKey(date) {
  const p = tzParts(date);
  return `${p.year}-${String(p.month).padStart(2, "0")}-${String(p.day).padStart(2, "0")}`;
}

function hourOf(date) {
  return tzParts(date).hour;
}

function computeDashboard(cakes, sales, settings, period = "daily") {
  const now = new Date();
  const todayStr = dayKey(now);
  const threshold = Math.max(1, parseInt(settings.low_stock_threshold || "4", 10) || 4);
  const cakeMap = new Map(cakes.map((c) => [c.id, c]));

  const enriched = sales
    .map((s) => {
      const dt = new Date(s.sold_at);
      const cake = cakeMap.get(s.cake_id);
      const revenue = Math.round(s.quantity * s.unit_price * 100) / 100;
      const cost = Math.round(s.quantity * s.unit_cost * 100) / 100;
      const profit = Math.round((revenue - cost) * 100) / 100;
      return {
        ...s,
        _dt: dt,
        _day: dayKey(dt),
        cake_name: cake ? cake.name : "Removed Item",
        cake_category: cake ? cake.category : "Other",
        cake_image_url: cake ? cake.image_url : "",
        revenue,
        cost,
        profit,
      };
    })
    .sort((a, b) => b._dt - a._dt);

  const summarize = (subset) => {
    const rev = Math.round(subset.reduce((a, x) => a + x.revenue, 0) * 100) / 100;
    const cost = Math.round(subset.reduce((a, x) => a + x.cost, 0) * 100) / 100;
    const profit = Math.round((rev - cost) * 100) / 100;
    const units = subset.reduce((a, x) => a + x.quantity, 0);
    const margin = rev > 0 ? Math.round((profit / rev) * 1000) / 10 : 0;

    const byCake = new Map();
    for (const x of subset) {
      if (!byCake.has(x.cake_id)) {
        const cObj = cakeMap.get(x.cake_id) || {};
        byCake.set(x.cake_id, {
          cake_id: x.cake_id,
          name: x.cake_name,
          category: x.cake_category,
          image_url: x.cake_image_url,
          units_sold: 0,
          revenue: 0,
          cost: 0,
          profit: 0,
          stock_qty: cObj.stock_qty ?? 0,
        });
      }
      const row = byCake.get(x.cake_id);
      row.units_sold += x.quantity;
      row.revenue = Math.round((row.revenue + x.revenue) * 100) / 100;
      row.cost = Math.round((row.cost + x.cost) * 100) / 100;
      row.profit = Math.round((row.profit + x.profit) * 100) / 100;
    }

    const comparison = Array.from(byCake.values()).sort((a, b) => b.revenue - a.revenue || b.units_sold - a.units_sold);
    for (const row of comparison) {
      row.margin_pct = row.revenue > 0 ? Math.round((row.profit / row.revenue) * 1000) / 10 : 0;
    }

    const topSelling = comparison.reduce((best, r) => (!best || r.units_sold > best.units_sold ? r : best), null);
    const highestProfit = comparison.reduce((best, r) => (!best || r.profit > best.profit ? r : best), null);
    return { revenue: rev, cost, net_profit: profit, margin_pct: margin, units_sold: units, order_count: subset.length, top_selling_cake: topSelling, highest_profit_cake: highestProfit, cake_comparison: comparison };
  };

  const k7 = dayKey(new Date(now.getTime() - 6 * 86400_000));
  const k30 = dayKey(new Date(now.getTime() - 29 * 86400_000));

  const todaySales = enriched.filter((x) => x._day === todayStr);
  const weekSales = enriched.filter((x) => x._day >= k7);
  const monthSales = enriched.filter((x) => x._day >= k30);
  const todayStats = summarize(todaySales);

  const resolvedPeriod = period === "weekly" || period === "monthly" ? period : "daily";
  const periodSales = resolvedPeriod === "weekly" ? weekSales : resolvedPeriod === "monthly" ? monthSales : todaySales;
  const periodStats = summarize(periodSales);

  const trend = [];
  if (resolvedPeriod === "daily") {
    for (let h = 8; h < 22; h += 1) {
      const bucket = todaySales.filter((x) => hourOf(x._dt) === h);
      const ap = h < 12 ? "AM" : "PM";
      const h12 = h === 0 ? 12 : h > 12 ? h - 12 : h;
      trend.push({
        label: `${h12}${ap}`,
        date_key: `${String(h).padStart(2, "0")}:00`,
        revenue: Math.round(bucket.reduce((a, x) => a + x.revenue, 0) * 100) / 100,
        cost: Math.round(bucket.reduce((a, x) => a + x.cost, 0) * 100) / 100,
        profit: Math.round(bucket.reduce((a, x) => a + x.profit, 0) * 100) / 100,
        units: bucket.reduce((a, x) => a + x.quantity, 0),
      });
    }
  } else {
    const days = resolvedPeriod === "weekly" ? 7 : 30;
    for (let offset = days - 1; offset >= 0; offset -= 1) {
      const d = new Date(now.getTime() - offset * 86400_000);
      const dk = dayKey(d);
      const bucket = enriched.filter((x) => x._day === dk);
      const label = resolvedPeriod === "weekly"
        ? (offset === 0 ? "Today" : d.toLocaleDateString("en-US", { weekday: "short", timeZone: SHOP_TZ }))
        : d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", timeZone: SHOP_TZ });
      trend.push({
        label,
        date_key: dk,
        revenue: Math.round(bucket.reduce((a, x) => a + x.revenue, 0) * 100) / 100,
        cost: Math.round(bucket.reduce((a, x) => a + x.cost, 0) * 100) / 100,
        profit: Math.round(bucket.reduce((a, x) => a + x.profit, 0) * 100) / 100,
        units: bucket.reduce((a, x) => a + x.quantity, 0),
      });
    }
  }

  const hourSource = periodSales.length ? periodSales : weekSales;
  const hourMap = new Map();
  for (let h = 8; h < 22; h += 1) hourMap.set(h, { revenue: 0, profit: 0, units: 0, orders: 0 });
  for (const x of hourSource) {
    const h = hourOf(x._dt);
    if (hourMap.has(h)) {
      const b = hourMap.get(h);
      b.revenue += x.revenue;
      b.profit += x.profit;
      b.units += x.quantity;
      b.orders += 1;
    }
  }
  const maxUnits = Math.max(0, ...Array.from(hourMap.values()).map((v) => v.units));
  const peakHours = Array.from(hourMap.entries()).map(([h, b]) => {
    const ap = h < 12 ? "a" : "p";
    const h12 = h === 0 ? 12 : h > 12 ? h - 12 : h;
    return {
      hour: h,
      label: `${h12}${ap}`,
      revenue: Math.round(b.revenue * 100) / 100,
      profit: Math.round(b.profit * 100) / 100,
      units: b.units,
      orders: b.orders,
      is_peak: maxUnits > 0 && b.units >= maxUnits * 0.78,
    };
  });

  const lowStockCakes = cakes.filter((c) => c.is_available && c.stock_qty <= threshold).sort((a, b) => a.stock_qty - b.stock_qty);
  const recommendations = [];
  if (lowStockCakes.length) {
    const out = lowStockCakes.filter((c) => c.stock_qty === 0);
    if (out.length) {
      const names = out.slice(0, 2).map((c) => c.name).join(", ");
      recommendations.push({
        type: "stock_alert",
        severity: "urgent",
        title: `Out of stock: ${names}`,
        detail: "Queue a fresh batch immediately or pause menu visibility until baked.",
        cake_id: out[0].id,
        meta: { out_of_stock: true, names },
      });
    } else {
      const topLow = lowStockCakes[0];
      recommendations.push({
        type: "stock_alert",
        severity: "warning",
        title: `Low tray alert: ${topLow.name} (${topLow.stock_qty} left)`,
        detail: `Below your ${threshold}-unit threshold. Prep a fresh batch soon.`,
        cake_id: topLow.id,
        meta: { out_of_stock: false, name: topLow.name, stock_qty: topLow.stock_qty, threshold },
      });
    }
  }

  const weekStats = summarize(weekSales);
  const weekUnits = new Map(weekStats.cake_comparison.map((r) => [r.cake_id, r.units_sold]));
  const winners = cakes
    .filter((c) => c.is_available && c.selling_price > 0)
    .map((c) => {
      const m = ((c.selling_price - c.cost_price) / c.selling_price) * 100;
      const sold7 = weekUnits.get(c.id) || 0;
      return { c, m: Math.round(m * 10) / 10, sold7, score: sold7 * m };
    })
    .filter((x) => x.m >= 50 && x.sold7 >= 3)
    .sort((a, b) => b.score - a.score);

  if (winners.length) {
    const w = winners[0];
    recommendations.push({
      type: "bake_more",
      severity: "positive",
      title: `Bake more ${w.c.name}`,
      detail: `Strong ${w.m}% margin with ${w.sold7} sold this week—prioritize extra prep before rush hour.`,
      cake_id: w.c.id,
      meta: { name: w.c.name, margin_pct: w.m, sold_7d: w.sold7 },
    });
  }

  const thin = cakes
    .filter((c) => c.selling_price > 0 && ((c.selling_price - c.cost_price) / c.selling_price) * 100 < 30)
    .sort((a, b) => ((a.selling_price - a.cost_price) / a.selling_price) - ((b.selling_price - b.cost_price) / b.selling_price));
  if (thin.length) {
    const item = thin[0];
    const m = Math.round(((item.selling_price - item.cost_price) / item.selling_price) * 1000) / 10;
    recommendations.push({
      type: "margin_alert",
      severity: "warning",
      title: `Thin margin on ${item.name} (${m}%)`,
      detail: "Ingredient cost eats most of the price. Consider adjusting price or trimming portion cost.",
      cake_id: item.id,
      meta: { name: item.name, margin_pct: m },
    });
  }

  const slow = cakes
    .filter((c) => c.is_available && (weekUnits.get(c.id) || 0) <= 2)
    .sort((a, b) => (weekUnits.get(a.id) || 0) - (weekUnits.get(b.id) || 0));
  if (slow.length) {
    const item = slow[0];
    const sold7 = weekUnits.get(item.id) || 0;
    recommendations.push({
      type: "slow_mover",
      severity: "info",
      title: `Slow mover: ${item.name} (${sold7} sold / 7d)`,
      detail: "Try pairing with coffee as an afternoon combo or bake smaller batches to cut waste.",
      cake_id: item.id,
      meta: { name: item.name, sold_7d: sold7 },
    });
  }

  const bestHour = peakHours.reduce((b, c) => (!b || c.units > b.units ? c : b), null);
  if (bestHour && bestHour.units > 0) {
    const fmtHr = (hr) => `${hr === 0 ? 12 : hr > 12 ? hr - 12 : hr}:00 ${hr < 12 ? "AM" : "PM"}`;
    const start = fmtHr(bestHour.hour);
    const end = fmtHr((bestHour.hour + 1) % 24);
    recommendations.push({
      type: "peak_hours",
      severity: "info",
      title: `Peak rush: ${start} – ${end}`,
      detail: `${bestHour.units} units moved in your busiest hour. Have fresh counter trays ready 30 mins early.`,
      meta: { start, end, units: bestHour.units },
    });
  }

  return {
    period: resolvedPeriod,
    today_summary: { ...todayStats, low_stock_cakes: lowStockCakes },
    recommendations,
    analytics: {
      summary: periodStats,
      trend,
      peak_hours: peakHours,
      cake_comparison: periodStats.cake_comparison,
      sales: periodSales.map(({ _dt, _day, ...rest }) => rest),
    },
  };
}

export default async (req) => {
  try {
    const url = new URL(req.url);
    let path = url.pathname;
    path = path.replace(/^\/\.netlify\/functions\/api/, "").replace(/^\/api/, "");
    if (!path.startsWith("/")) path = `/${path}`;

    // Serve uploaded blob images
    if (path.startsWith("/storage/") && req.method === "GET") {
      const key = decodeURIComponent(path.replace(/^\/storage\/(cakes\/)?/, ""));
      const imgStore = getStore("patisserie-images");
      const entry = await imgStore.getWithMetadata(key, { type: "arrayBuffer" });
      if (!entry) return new Response("Not found", { status: 404 });
      return new Response(entry.data, {
        headers: { "Content-Type": entry.metadata?.contentType || "image/png", "Cache-Control": "public, max-age=31536000" },
      });
    }

    const ctx = await loadState();
    const health = {
      ok: true,
      provider: ctx.mode === "supabase" ? "supabase" : "netlify_blobs",
      configured: true,
      storage: ctx.mode === "supabase" ? "supabase_storage" : "netlify_blobs",
      database: ctx.mode === "supabase" ? ctx.sb.url : "Netlify Blobs",
    };

    if (path === "/health" && req.method === "GET") {
      return Response.json(health);
    }

    if (path === "/bootstrap" && req.method === "GET") {
      const period = url.searchParams.get("period") || "daily";
      return Response.json({
        health,
        cakes: ctx.data.cakes,
        settings: ctx.data.settings,
        dashboard: computeDashboard(ctx.data.cakes, ctx.data.sales, ctx.data.settings, period),
      });
    }

    if (path === "/dashboard" && req.method === "GET") {
      const period = url.searchParams.get("period") || "daily";
      return Response.json(computeDashboard(ctx.data.cakes, ctx.data.sales, ctx.data.settings, period));
    }

    if (path === "/cakes" && req.method === "GET") {
      return Response.json({ cakes: ctx.data.cakes });
    }

    if (path === "/cakes" && req.method === "POST") {
      const body = await req.json();
      const name = String(body.name || "").trim();
      const selling_price = Number(body.selling_price);
      const cost_price = Number(body.cost_price);
      const stock_qty = parseInt(body.stock_qty ?? 0, 10);
      if (!name) return Response.json({ error: "Cake name is required.", code: "VALIDATION_ERROR" }, { status: 400 });
      if (!Number.isFinite(selling_price) || selling_price <= 0) return Response.json({ error: "Selling price must be greater than 0.", code: "VALIDATION_ERROR" }, { status: 400 });
      if (!Number.isFinite(cost_price) || cost_price < 0) return Response.json({ error: "Cost price cannot be negative.", code: "VALIDATION_ERROR" }, { status: 400 });

      if (name.length > 80) return Response.json({ error: "Cake name must be 80 characters or fewer.", code: "VALIDATION_ERROR" }, { status: 400 });
      if (!Number.isInteger(stock_qty) || stock_qty < 0) return Response.json({ error: "Stock quantity cannot be negative.", code: "VALIDATION_ERROR" }, { status: 400 });

      const cake = {
        id: crypto.randomUUID(),
        name,
        category: String(body.category || "Cakes").trim() || "Cakes",
        selling_price: Math.round(selling_price * 100) / 100,
        cost_price: Math.round(cost_price * 100) / 100,
        stock_qty,
        is_available: body.is_available !== false,
        description: String(body.description || "").trim(),
        image_url: String(body.image_url || "").trim(),
        created_at: new Date().toISOString(),
      };

      if (ctx.mode === "supabase") {
        await sbFetch(ctx.sb, "/rest/v1/cakes", { method: "POST", body: JSON.stringify(cake) });
      } else {
        ctx.data.cakes.unshift(cake);
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ cake }, { status: 201 });
    }

    if (path.startsWith("/cakes/") && (req.method === "PATCH" || req.method === "PUT")) {
      const id = decodeURIComponent(path.replace(/^\/cakes\//, ""));
      const body = await req.json();
      const idx = ctx.data.cakes.findIndex((c) => c.id === id);
      if (idx === -1) return Response.json({ error: "Cake item not found." }, { status: 404 });

      const bad = (error) => Response.json({ error, code: "VALIDATION_ERROR" }, { status: 400 });
      if ("name" in body && !String(body.name || "").trim()) return bad("Cake name is required.");
      if ("selling_price" in body && !(Number(body.selling_price) > 0)) return bad("Selling price must be greater than 0.");
      if ("cost_price" in body && !(Number(body.cost_price) >= 0)) return bad("Cost price cannot be negative.");
      if ("stock_qty" in body && !(parseInt(body.stock_qty, 10) >= 0)) return bad("Stock quantity cannot be negative.");

      const merged = { ...ctx.data.cakes[idx] };
      if ("name" in body) merged.name = String(body.name || "").trim();
      if ("category" in body) merged.category = String(body.category || "Cakes").trim();
      if ("selling_price" in body) merged.selling_price = Math.round(Number(body.selling_price) * 100) / 100;
      if ("cost_price" in body) merged.cost_price = Math.round(Number(body.cost_price) * 100) / 100;
      if ("stock_qty" in body) merged.stock_qty = Math.max(0, parseInt(body.stock_qty, 10) || 0);
      if ("is_available" in body) merged.is_available = Boolean(body.is_available);
      if ("description" in body) merged.description = String(body.description || "").trim();
      if ("image_url" in body) merged.image_url = String(body.image_url || "").trim();

      if (ctx.mode === "supabase") {
        await sbFetch(ctx.sb, `/rest/v1/cakes?id=eq.${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(merged) });
      } else {
        ctx.data.cakes[idx] = merged;
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ cake: merged });
    }

    if (path.startsWith("/cakes/") && req.method === "DELETE") {
      const id = decodeURIComponent(path.replace(/^\/cakes\//, ""));
      if (ctx.mode === "supabase") {
        await sbFetch(ctx.sb, `/rest/v1/cakes?id=eq.${encodeURIComponent(id)}`, { method: "DELETE" });
      } else {
        ctx.data.cakes = ctx.data.cakes.filter((c) => c.id !== id);
        ctx.data.sales = ctx.data.sales.filter((s) => s.cake_id !== id);
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ deleted: true, id });
    }

    if (path === "/sales" && req.method === "POST") {
      const body = await req.json();
      const cake_id = String(body.cake_id || "").trim();
      const quantity = parseInt(body.quantity ?? 1, 10);
      const cakeIdx = ctx.data.cakes.findIndex((c) => c.id === cake_id);
      if (cakeIdx === -1) return Response.json({ error: "Cake item not found." }, { status: 404 });
      if (!Number.isInteger(quantity) || quantity < 1) return Response.json({ error: "Quantity must be >= 1." }, { status: 400 });

      const cake = ctx.data.cakes[cakeIdx];
      const unit_price = body.unit_price !== undefined && body.unit_price !== null && body.unit_price !== "" ? Number(body.unit_price) : cake.selling_price;
      if (!Number.isFinite(unit_price) || unit_price < 0) return Response.json({ error: "Custom unit price must be a valid number.", code: "VALIDATION_ERROR" }, { status: 400 });
      const soldAt = body.sold_at ? new Date(body.sold_at) : new Date();
      if (Number.isNaN(soldAt.getTime())) return Response.json({ error: `Invalid timestamp format: ${body.sold_at}`, code: "VALIDATION_ERROR" }, { status: 400 });
      const sale = {
        id: crypto.randomUUID(),
        cake_id,
        quantity,
        unit_price: Math.round(unit_price * 100) / 100,
        unit_cost: cake.cost_price,
        sold_at: soldAt.toISOString(),
      };
      const newStock = Math.max(0, cake.stock_qty - quantity);

      if (ctx.mode === "supabase") {
        await sbFetch(ctx.sb, "/rest/v1/sales", { method: "POST", body: JSON.stringify(sale) });
        await sbFetch(ctx.sb, `/rest/v1/cakes?id=eq.${encodeURIComponent(cake_id)}`, { method: "PATCH", body: JSON.stringify({ stock_qty: newStock }) });
      } else {
        ctx.data.sales.unshift(sale);
        ctx.data.cakes[cakeIdx].stock_qty = newStock;
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ sale }, { status: 201 });
    }

    if (path.startsWith("/sales/") && req.method === "DELETE") {
      const id = decodeURIComponent(path.replace(/^\/sales\//, ""));
      const sIdx = ctx.data.sales.findIndex((s) => s.id === id);
      if (sIdx === -1) return Response.json({ error: "Sale not found." }, { status: 404 });
      const sale = ctx.data.sales[sIdx];
      const cIdx = ctx.data.cakes.findIndex((c) => c.id === sale.cake_id);

      if (ctx.mode === "supabase") {
        await sbFetch(ctx.sb, `/rest/v1/sales?id=eq.${encodeURIComponent(id)}`, { method: "DELETE" });
        if (cIdx !== -1) {
          await sbFetch(ctx.sb, `/rest/v1/cakes?id=eq.${encodeURIComponent(sale.cake_id)}`, {
            method: "PATCH",
            body: JSON.stringify({ stock_qty: ctx.data.cakes[cIdx].stock_qty + sale.quantity }),
          });
        }
      } else {
        ctx.data.sales.splice(sIdx, 1);
        if (cIdx !== -1) ctx.data.cakes[cIdx].stock_qty += sale.quantity;
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ deleted: true, id });
    }

    if (path === "/upload-image" && req.method === "POST") {
      const form = await req.formData();
      const file = form.get("file");
      if (!file || typeof file === "string") {
        return Response.json({ error: "Please choose an image file." }, { status: 400 });
      }
      const bytes = await file.arrayBuffer();
      if (!bytes.byteLength) return Response.json({ error: "Uploaded file is empty.", code: "VALIDATION_ERROR" }, { status: 400 });
      if (bytes.byteLength > 5 * 1024 * 1024) return Response.json({ error: "Image must be smaller than 5 MB.", code: "VALIDATION_ERROR" }, { status: 400 });
      let ext = (file.name.split(".").pop() || "png").toLowerCase();
      if (!["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(ext)) {
        return Response.json({ error: "Supported image formats: PNG, JPG, WEBP, GIF, SVG.", code: "VALIDATION_ERROR" }, { status: 400 });
      }
      const key = `${crypto.randomUUID()}.${ext}`;
      if (ctx.mode === "supabase") {
        const upRes = await fetch(`${ctx.sb.url}/storage/v1/object/${ctx.sb.bucket}/cakes/${key}`, {
          method: "POST",
          headers: { apikey: ctx.sb.key, Authorization: `Bearer ${ctx.sb.key}`, "Content-Type": file.type || "image/png", "x-upsert": "true" },
          body: bytes,
        });
        if (!upRes.ok) throw new Error("Supabase Storage upload failed.");
        return Response.json({ image_url: `${ctx.sb.url}/storage/v1/object/public/${ctx.sb.bucket}/cakes/${key}` });
      }
      const imgStore = getStore("patisserie-images");
      await imgStore.set(key, bytes, { metadata: { contentType: file.type || "image/png" } });
      return Response.json({ image_url: `/storage/cakes/${key}` });
    }

    if (path === "/settings" && req.method === "PATCH") {
      const body = await req.json();
      const allowed = ["shop_name", "currency", "low_stock_threshold", "daily_target_revenue", "language", "theme"];
      const updated = { ...ctx.data.settings };
      const rows = [];
      for (const k of allowed) {
        if (k in body) {
          const v = String(body[k]).trim();
          const fail = (error) => Response.json({ error, code: "VALIDATION_ERROR" }, { status: 400 });
          if (k === "language" && !["en", "mr"].includes(v)) return fail("Language must be 'en' or 'mr'.");
          if (k === "theme" && !["light", "dark"].includes(v)) return fail("Theme must be 'light' or 'dark'.");
          if (k === "low_stock_threshold" && !(/^\d+$/.test(v) && parseInt(v, 10) >= 1)) return fail("Low stock threshold must be a whole number >= 1.");
          if (k === "daily_target_revenue" && !(Number.isFinite(Number(v)) && v !== "" && Number(v) >= 0)) return fail("Daily target revenue must be >= 0.");
          updated[k] = v;
          rows.push({ key: k, value: updated[k] });
        }
      }
      if (ctx.mode === "supabase") {
        if (rows.length) {
          await sbFetch(ctx.sb, "/rest/v1/shop_settings", { method: "POST", body: JSON.stringify(rows), headers: { Prefer: "resolution=merge-duplicates" } });
        }
      } else {
        ctx.data.settings = updated;
        await ctx.store.setJSON("ledger", ctx.data);
      }
      return Response.json({ settings: updated });
    }

    return Response.json({ error: "Endpoint not found" }, { status: 404 });
  } catch (err) {
    return Response.json({ error: err.message || "Server error", code: "DB_UNAVAILABLE" }, { status: 503 });
  }
};
