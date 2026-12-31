// Credit Spend Reporting page. Plain ESM, no build step: react, the app SDK and its
// ui components come from the dashboard import map. The backend returns JSON
// (GET /api/data?range=week|month|year&start=...&nodes=<peer ids>); every chart is inline SVG coloured
// from the host theme tokens. The instance bar at the top picks which instances' data is summed.
import { createElement as h, Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useAppApi } from "@kirocrew/app-sdk";
import { Card, CardTitle, Btn, StatCard, ContentSkeleton } from "@kirocrew/app-sdk/ui";

const BASE = "/apps/credit-usage-app/api";
const LEVELS = ["week", "month", "year"];

// Every user-visible string lives here (one place for a later translation pass). Entries keyed by
// level ("week" | "month" | "year") or resolution ("hour" | "day" | "month") change wording with it.
const STR = {
  app: "Credit Spend Reporting",
  levels: { week: "Week", month: "Month", year: "Year" },
  levelPicker: "Zoom level",
  prev: { week: "Previous week", month: "Previous month", year: "Previous year" },
  next: { week: "Next week", month: "Next month", year: "Next year" },
  thisPeriod: { week: "This week", month: "This month", year: "This year" },
  intro: "Credit spend recorded by this gateway only; excludes IDE, CLI and web use.",
  zoneNote: "Days and hours are in {tz}.",
  creditsThis: { week: "Credits this week", month: "Credits this month", year: "Credits this year" },
  activeDays: "Active days",
  avgPerActive: "Average per active day",
  busiest: { week: "Busiest hour", month: "Busiest day", year: "Busiest month" },
  none: "none",
  glance: { week: "Week at a glance", month: "Month at a glance", year: "Year at a glance" },
  glanceSub: { week: "share of the week's credits", month: "share of the month's credits", year: "share of the year's credits" },
  glanceTail: "; slice colours match the bar charts below",
  pieAria: { week: "Share of the week's credits by ", month: "Share of the month's credits by ", year: "Share of the year's credits by " },
  by: "by ",
  perSlot: { hour: "credits per hour", day: "credits per day", month: "credits per month" },
  stackedBy: ", stacked by ",
  cumulativeNote: "; line = running cumulative total (right axis)",
  yAxis: { hour: "credits/hour", day: "credits/day", month: "credits/month" },
  cumulative: "cumulative",
  sections: {
    agent: ["By agent", "who spent it", "agent"],
    surface: ["By surface", "where it ran", "surface"],
    model: ["By model", "", "model (blank/auto = server-side dynamic selection)"],
    user: ["By user", "who asked for it", "initiating user (scheduled = cron, system = background housekeeping, unknown = no durable signal; children inherit their creator's user)"],
  },
  sessTitle: { week: "By session \u2014 which conversation", month: "By session \u2014 which conversation", year: "Top sessions by spend" },
  sessBlurb: "one row per conversation; subagents are chained into the session that spawned them. The bar splits each session's spend by agent (same colours as the by-agent chart).",
  sessBlurbYear: " In the year view sessions are a flat roll-up sorted by spend.",
  th: { session: "Session", active: "Active", credits: "Credits" , bar: "Spend by agent" },
  pct: { week: "% wk.", month: "% mo.", year: "% yr." },
  showing: "showing ",
  of: " of ",
  loadMore: "Load more",
  loadingMore: "Loading\u2026",
  loadFail: "Could not load more: ",
  slotTotal: { hour: "hour total: ", day: "day total: ", month: "month total: " },
  cumulativeTip: "cumulative: ",
  forked: "forked from", dispatched: "dispatched by", workflowRun: "workflow run launched by",
  nested: "nested under", sessionAbove: " the session above", conductor: "conductor",
  barColour: "bar colour in the effort row",
  loadError: "Could not load the report: ",
  openPrefix: "Open ",
  instanceChart: "instance",
  introMerged: "Credit spend summed across the selected instances; each one reports only what its own gateway recorded.",
  nodes: {
    label: "Instances",
    local: "this instance",
    pickerLabel: "Instances to include",
    add: "Add instance",
    cancel: "Cancel",
    remove: "Remove ",
    name: "Name", url: "Share URL", token: "Share token",
    namePh: "dev box", urlPh: "http://100.x.y.z:port", tokenPh: "paste the token from that instance's Share panel",
    save: "Add",
    saving: "Adding\u2026",
    addHint: "Open Share this instance on the other instance and paste its share URL and token here. Without Tailscale, use any URL that reaches that instance's backend from this machine, such as an SSH port-forward.",
    share: "Share this instance",
    shareHide: "Hide share details",
    shareOn: "Share this instance (sharing on)",
    shareBody: "On the other instance, open Credit Spend Reporting, choose Add instance, and paste this URL and token. The token lets whoever holds it read this instance's spend data, session titles included; it is shown only here.",
    shareUrl: "Share URL", shareToken: "Token",
    copy: "Copy", copied: "Copied",
    waiting: "Listening on your Tailscale address and waiting for another instance to connect. If none connects before you close this panel, sharing stops.",
    persistent: "Connected: {peers}. The listener stays on and starts again with the app until you stop sharing.",
    lastSeen: "{addr}, last read {when}",
    stop: "Stop sharing",
    stopped: "Sharing is stopped. Close and reopen this panel to share again.",
    noTailnet: "Could not share over Tailscale: {why}. Another instance can still reach this backend through an SSH port-forward to 127.0.0.1 port {port}.",
    failed: "Could not read {name}: ",
    unreadable: "Could not load instances: ",
    tzDiffer: "Instances in different time zones bucket their days in their own zone ({zones}); a day label here is each instance's own local date.",
  },
};

const pad = (n) => String(n).padStart(2, "0");
const utc = (isoDate) => new Date(isoDate.slice(0, 10) + "T00:00:00Z");
const isoOf = (d) => d.toISOString().slice(0, 10);
const addDays = (isoDate, n) => isoOf(new Date(utc(isoDate).getTime() + n * 86400000));
const mondayOf = (isoDate) => addDays(isoDate, -((utc(isoDate).getUTCDay() + 6) % 7)); // Mon-Sun weeks
// A period id: week = its Monday (YYYY-MM-DD), month = YYYY-MM, year = YYYY.
const pid = (level, isoDate) => (level === "week" ? mondayOf(isoDate) : level === "month" ? isoDate.slice(0, 7) : isoDate.slice(0, 4));
const shiftId = (level, id, dir) => {
  if (level === "week") return addDays(id, 7 * dir);
  if (level === "year") return String(+id + dir);
  const t = +id.slice(0, 4) * 12 + (+id.slice(5) - 1) + dir;
  return `${Math.floor(t / 12)}-${pad((t % 12) + 1)}`;
};
const fmt = (isoDate, opts) => utc(isoDate).toLocaleString(undefined, { timeZone: "UTC", ...opts });
const periodTitle = (level, start, end) => {
  if (level === "year") return start.slice(0, 4);
  if (level === "month") return fmt(start, { month: "long", year: "numeric" });
  const last = addDays(end, -1);
  const sameMonth = start.slice(0, 7) === last.slice(0, 7), sameYear = start.slice(0, 4) === last.slice(0, 4);
  const a = fmt(start, { month: "short", day: "numeric", ...(sameYear ? {} : { year: "numeric" }) });
  const b = sameMonth ? fmt(last, { day: "numeric" }) : fmt(last, { month: "short", day: "numeric" });
  return `${a}\u2013${b}, ${last.slice(0, 4)}`;
};
// Axis slot keys: day "YYYY-MM-DD", hour "YYYY-MM-DDTHH", month "YYYY-MM".
const slotName = (res, key) => {
  if (res === "month") return fmt(key + "-01", { month: "long", year: "numeric" });
  const day = fmt(key, { weekday: "short", month: "short", day: "numeric" });
  return res === "hour" ? `${day} ${key.slice(11)}:00` : day;
};
// Label under a bar, or null to skip it (168 hourly bars: weekday at each midnight and every 6th hour;
// `sparse` drops the hour ticks when 6 bars are narrower than the rotated 11px text).
const axisLabel = (res, key, sparse) => {
  if (res === "month") return fmt(key + "-01", { month: "short" });
  if (res === "day") return key.slice(5);
  const hh = +key.slice(11);
  if (hh === 0) return fmt(key, { weekday: "short" });
  return hh % 6 === 0 && !sparse ? pad(hh) + ":00" : null;
};
const n1 = (v) => v.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const n2 = (v) => v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

// Category colours: the backend sends palette slots; slot -1 is the grey "other" bucket.
// They map to the host theme's own tokens, so every dashboard theme recolours the charts.
const SLOTS = [
  "var(--accent)", "var(--warn)", "var(--info)", "var(--danger)", "var(--aim)", "var(--ok)",
  "color-mix(in srgb, var(--accent) 50%, var(--aim))",
  "color-mix(in srgb, var(--warn) 55%, var(--danger))",
  "color-mix(in srgb, var(--info) 50%, var(--ok))",
  "color-mix(in srgb, var(--aim) 50%, var(--danger))",
];
const colorOf = (slot) => (slot == null || slot < 0 ? "var(--muted)" : SLOTS[slot % SLOTS.length]);

const CSS = `
.cu-wrap{display:flex;flex-direction:column;gap:16px;padding:16px 24px 32px;min-width:0}
.cu-pies{display:flex;flex-wrap:wrap;gap:24px}
.cu-pie{flex:1 1 260px;min-width:0;display:flex;flex-direction:column;align-items:center}
.cu-pie svg{display:block;width:260px;height:260px;flex:none}
.cu-lab{font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:0 0 8px;align-self:flex-start}
.cu-legend{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:14px;line-height:1.3;color:var(--text)}
.cu-legend.col{display:grid;grid-template-columns:repeat(auto-fit,minmax(max(150px,45%),1fr));gap:4px 16px;width:100%;margin-top:8px}
.cu-legend.col .cu-it{align-items:flex-start;min-width:0}
.cu-legend.col .cu-sw{margin-top:2px}
.cu-legend.col .t{min-width:0;overflow-wrap:anywhere}
.cu-it{display:inline-flex;align-items:center;gap:8px;cursor:pointer;background:none;border:0;padding:0;font:inherit;color:inherit;text-align:left}
.cu-it.off .t{text-decoration:line-through;opacity:.5}
.cu-sw{width:14px;height:14px;border-radius:2px;flex:none;display:inline-block}
.cu-chart{position:relative;width:100%}
.cu-chart svg{display:block;width:100%}
.cu-axis{fill:var(--muted);font-size:12px}
.cu-grid{stroke:var(--border);stroke-width:1}
.cu-hit{outline:none}
.cu-hit.go{cursor:pointer}
.cu-hit.go:focus-visible{stroke:var(--accent);stroke-width:2}
.cu-tip{position:absolute;top:8px;pointer-events:none;z-index:2;background:var(--bg-elevated,var(--card));color:var(--text);
 border:1px solid var(--border-strong,var(--border));border-radius:8px;padding:8px 10px;font-size:13px;white-space:nowrap}
.cu-tip b{color:var(--text-strong)}
.cu-tbl{width:100%;border-collapse:collapse;font-size:13px}
.cu-tbl th,.cu-tbl td{padding:5px 8px;border-bottom:1px solid var(--border);text-align:left;vertical-align:middle}
.cu-tbl th{color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.04em;font-size:11px;white-space:nowrap}
.cu-tbl .num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.cu-tbl .act{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}
.cu-tbl td.name{max-width:26rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-strong)}
.cu-tbl tr.comp td.num{font-style:italic;padding-right:2em}
.cu-tbl .nonsess{color:var(--muted);font-style:italic}
.cu-tbl .mark{color:var(--muted);margin-right:.35rem}
.cu-tbl .cond{color:var(--warn);letter-spacing:.1em;margin-right:.3rem;font-family:'Apple Symbols','Noto Music','Symbola','Segoe UI Symbol',serif}
.cu-tbl th.bar,.cu-tbl td.bar{width:36%;min-width:10rem}
.cu-bar{display:flex;width:100%;height:12px;border-radius:3px;overflow:hidden;background:var(--border)}
.cu-bar span{height:100%}
.cu-bar-top{position:sticky;top:0;z-index:20;display:flex;align-items:center;justify-content:space-between;gap:12px;
 margin:-16px -24px 0;padding:12px 24px;background:var(--bg);border-bottom:1px solid var(--border);box-shadow:0 2px 6px rgba(0,0,0,.12)}
.cu-title{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:1.5rem;font-weight:700;letter-spacing:-.01em;color:var(--text-strong)}
.cu-nav{display:flex;align-items:center;gap:12px;flex:none;margin-left:auto}
.cu-seg{display:inline-flex;gap:4px}
.cu-arrows{display:inline-flex;gap:8px}
.cu-intro{display:flex;align-items:center;justify-content:space-between;gap:12px;color:var(--muted);font-size:14px}
.cu-intro span{min-width:0}
.cu-intro button{flex:none}
.cu-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
.cu-more{display:flex;align-items:center;gap:12px;margin-top:12px;color:var(--muted);font-size:13px}
.cu-nodes{display:flex;flex-flow:row wrap;align-items:center;gap:8px 12px;font-size:14px;color:var(--text);min-width:0}
.cu-nodes>*{flex:0 0 auto;max-width:100%;box-sizing:border-box}
.cu-nodes .cu-lab{margin:0;align-self:center}
.cu-peers,.cu-acts{display:flex;flex-flow:row wrap;align-items:center;gap:8px;min-width:0}
.cu-chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--border);border-radius:999px;padding:3px 6px 3px 10px;
 background:var(--card);color:var(--text);font:inherit;cursor:pointer;white-space:nowrap}
.cu-chip[aria-checked=true]{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent);color:var(--text-strong)}
.cu-chip.cu-self{cursor:default;padding-right:10px}
.cu-chip:focus-visible,.cu-x:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.cu-chip .cu-x{border:0;background:none;color:var(--muted);cursor:pointer;font:inherit;padding:0 4px;border-radius:999px}
.cu-chip .cu-x:hover{color:var(--danger)}
.cu-form{display:flex;flex-direction:column;gap:8px;max-width:640px}
.cu-form label{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
.cu-form input{font:inherit;font-size:14px;text-transform:none;letter-spacing:0;padding:6px 8px;border-radius:6px;
 border:1px solid var(--border-strong,var(--border));background:var(--bg);color:var(--text)}
.cu-form .cu-row{display:flex;gap:8px;align-items:center}
.cu-note{font-size:13px;color:var(--muted)}
.cu-warn{font-size:13px;color:var(--warn)}
.cu-err{font-size:13px;color:var(--danger)}
.cu-mono{font-family:ui-monospace,Menlo,monospace;overflow-wrap:anywhere}
.cu-share{display:flex;flex-direction:column;gap:8px;max-width:760px;padding:12px;border:1px solid var(--border);border-radius:8px;background:var(--card);color:var(--text)}
.cu-kv{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.cu-kv .k{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;min-width:6.5rem}
.cu-kv code{font-family:ui-monospace,Menlo,monospace;font-size:13px;padding:3px 6px;border-radius:4px;background:var(--bg);color:var(--text-strong);overflow-wrap:anywhere}
@media (max-width:640px){.cu-bar-top{flex-wrap:wrap}.cu-title{flex:1 1 100%;font-size:1.2rem}.cu-nav{margin-left:0;width:100%;justify-content:space-between}}
`;

function Legend({ items, off, onToggle, column }) {
  return h("div", { className: "cu-legend" + (column ? " col" : "") },
    items.map((it) => h(onToggle ? "button" : "span", {
      key: it.name, type: onToggle ? "button" : undefined,
      className: "cu-it" + (off && off.has(it.name) ? " off" : ""),
      style: onToggle ? undefined : { cursor: "default" },
      onClick: onToggle ? () => onToggle(it.name) : undefined,
    }, h("span", { className: "cu-sw", style: { background: colorOf(it.slot) } }), h("span", { className: "t" }, it.name))));
}

function Pie({ chart, off, onToggle, level }) {
  const cats = chart.categories;
  const shown = cats.filter((c) => !off.has(c.name) && c.total > 0);
  const sum = shown.reduce((a, c) => a + c.total, 0);
  const R = 126, C = 130;
  let ang = -Math.PI / 2;
  const slices = shown.map((c) => {
    const frac = sum ? c.total / sum : 0;
    const a0 = ang, a1 = ang + frac * 2 * Math.PI;
    ang = a1;
    const tip = `${c.name}: ${n1(c.total)} credits (${(frac * 100).toFixed(1)}%)`;
    if (frac >= 0.9999) return h("circle", { key: c.name, cx: C, cy: C, r: R, fill: colorOf(c.slot), stroke: "var(--card)", strokeWidth: 2 }, h("title", null, tip));
    const p = (a) => `${C + R * Math.cos(a)} ${C + R * Math.sin(a)}`;
    return h("path", { key: c.name, fill: colorOf(c.slot), stroke: "var(--card)", strokeWidth: 2,
      d: `M${C} ${C}L${p(a0)}A${R} ${R} 0 ${a1 - a0 > Math.PI ? 1 : 0} 1 ${p(a1)}Z` }, h("title", null, tip));
  });
  return h("div", { className: "cu-pie" },
    h("div", { className: "cu-lab" }, STR.by + chart.name),
    h("svg", { viewBox: "0 0 260 260", width: 260, height: 260, role: "img", "aria-label": STR.pieAria[level] + chart.name },
      slices.length ? slices : h("circle", { cx: C, cy: C, r: R, fill: "none", stroke: "var(--border)" })),
    h(Legend, { items: cats, off, onToggle, column: true }));
}

const niceMax = (v) => {
  if (v <= 0) return 1;
  const e = 10 ** Math.floor(Math.log10(v)), r = v / e;
  return (r <= 1 ? 1 : r <= 2 ? 2 : r <= 5 ? 5 : 10) * e;
};
const tickLabel = (v) => (v >= 1000 ? `${+(v / 1000).toFixed(2)}k` : String(+v.toFixed(1)));

function useWidth(ref) {
  const [w, setW] = useState(900);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const set = () => { if (el.clientWidth > 0) setW(Math.max(320, Math.round(el.clientWidth))); };
    set();
    if (typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(set);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return w;
}

// Stacked bars (left axis) plus the running cumulative line (right axis) on a continuous axis
// (a slot with no spend is an empty column, not a missing one). `keys` are the slot keys,
// `res` the resolution (hour | day | month). onBarClick(i) makes a bar a keyboard-reachable link.
function BarChart({ keys, res, cats, cumulative, off, onBarClick, canClick }) {
  const ref = useRef(null);
  const W = useWidth(ref);
  const [hover, setHover] = useState(null);
  const H = 360, m = { t: 10, r: 60, b: 56, l: 56 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const vis = cats.filter((c) => !off.has(c.name));
  const n = keys.length;
  const totals = keys.map((_, i) => vis.reduce((a, c) => a + (c.values[i] || 0), 0));
  const yMax = niceMax(Math.max(0, ...totals));
  const y1Max = niceMax(Math.max(0, ...cumulative.filter((v) => v != null)));
  const y = (v) => m.t + ih - (v / yMax) * ih;
  const y1 = (v) => m.t + ih - (v / y1Max) * ih;
  const step = iw / n, bw = Math.max(1, step * (res === "hour" ? 0.7 : 0.8));
  const x = (i) => m.l + i * step;
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  const bars = [];
  for (let i = 0; i < n; i++) {
    let acc = 0;
    for (const c of vis) {
      const v = c.values[i] || 0;
      if (v <= 0) continue;
      bars.push(h("rect", { key: i + c.name, x: x(i) + (step - bw) / 2, width: bw, y: y(acc + v), height: Math.max(0, y(acc) - y(acc + v)), fill: colorOf(c.slot) }));
      acc += v;
    }
  }
  const line = cumulative.map((v, i) => (v == null ? null : `${x(i) + step / 2},${y1(v)}`)).filter(Boolean).join(" ");
  const tipLeft = hover == null ? 0 : Math.min(W - 230, Math.max(0, x(hover) + step + 8));
  const dayLines = res === "hour" ? keys.map((k, i) => (k.endsWith("T00") && i > 0 ? i : null)).filter((i) => i != null) : [];
  return h("div", { className: "cu-chart", ref },
    h("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", onMouseLeave: () => setHover(null) },
      ticks.map((t) => h("g", { key: t },
        h("line", { className: "cu-grid", x1: m.l, x2: m.l + iw, y1: y(yMax * t), y2: y(yMax * t) }),
        h("text", { className: "cu-axis", x: m.l - 6, y: y(yMax * t) + 4, textAnchor: "end" }, tickLabel(yMax * t)),
        h("text", { className: "cu-axis", x: m.l + iw + 6, y: y1(y1Max * t) + 4, style: { fill: "var(--text-strong)" } }, tickLabel(y1Max * t)))),
      dayLines.map((i) => h("line", { key: "dl" + i, className: "cu-grid", x1: x(i), x2: x(i), y1: m.t, y2: m.t + ih, strokeDasharray: "2 3" })),
      bars,
      h("polyline", { points: line, fill: "none", stroke: "var(--text-strong)", strokeWidth: 2.5, strokeLinejoin: "round" }),
      keys.map((k, i) => {
        const l = axisLabel(res, k, step * 6 < 14);
        return l == null ? null : h("text", { key: k, className: "cu-axis", textAnchor: "end",
          transform: `translate(${x(i) + step / 2 + 4},${m.t + ih + 8}) rotate(-90)`, dominantBaseline: "middle", style: { fontSize: 11 } }, l);
      }),
      h("text", { className: "cu-axis", transform: `translate(12,${m.t + ih / 2}) rotate(-90)`, textAnchor: "middle" }, STR.yAxis[res]),
      h("text", { className: "cu-axis", transform: `translate(${W - 8},${m.t + ih / 2}) rotate(90)`, textAnchor: "middle", style: { fill: "var(--text-strong)" } }, STR.cumulative),
      keys.map((k, i) => {
        const go = onBarClick && (!canClick || canClick(i));
        return h("rect", { key: "hit" + k, x: x(i), y: m.t, width: step, height: ih, fill: "transparent",
          className: "cu-hit" + (go ? " go" : ""), onMouseEnter: () => setHover(i),
          ...(go ? { tabIndex: 0, role: "link", "aria-label": STR.openPrefix + slotName(res, k),
            onClick: () => onBarClick(i), onFocus: () => setHover(i),
            onKeyDown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onBarClick(i); } } } : {}) });
      }),
      hover != null && h("rect", { x: x(hover), y: m.t, width: step, height: ih, fill: "var(--text)", opacity: 0.08, pointerEvents: "none" })),
    hover != null && h("div", { className: "cu-tip", style: { left: tipLeft } },
      h("b", null, slotName(res, keys[hover])),
      vis.filter((c) => (c.values[hover] || 0) > 0).map((c) => h("div", { key: c.name, style: { display: "flex", gap: 8, alignItems: "center" } },
        h("span", { className: "cu-sw", style: { background: colorOf(c.slot), width: 10, height: 10 } }), c.name + ": " + n2(c.values[hover]))),
      h("div", null, STR.slotTotal[res] + n2(totals[hover])),
      cumulative[hover] != null && h("div", null, STR.cumulativeTip + n2(cumulative[hover]))));
}

function SessionTable({ rows, agentItems, level }) {
  const how = { fork: STR.forked, worker: STR.dispatched, workflow: STR.workflowRun };
  return h(Fragment, null,
    h(Legend, { items: agentItems }),
    h("div", { style: { overflowX: "auto", marginTop: 8 } },
      h("table", { className: "cu-tbl" },
        h("thead", null, h("tr", null,
          h("th", null, STR.th.session), h("th", null, STR.th.active), h("th", { className: "num" }, STR.th.credits),
          h("th", { className: "num" }, STR.pct[level]), h("th", { className: "bar" }, STR.th.bar))),
        h("tbody", null, rows.map((r) => {
          const pad = { paddingLeft: r.depth * 14 };
          let name;
          if (r.emoji) name = h("span", { style: { fontWeight: 700 } }, h("span", { className: "cond", title: STR.conductor }, r.emoji), r.label);
          else if (r.component) name = h("span", { style: { ...pad, display: "inline-block" } },
            h("span", { className: "cu-sw", style: { width: 10, height: 10, marginRight: 6, background: colorOf(r.slot) }, title: STR.barColour }), r.label);
          else if (r.depth) name = h("span", { style: { ...pad, display: "inline-block" } },
            h("span", { className: "mark", title: (how[r.link] || STR.nested) + STR.sessionAbove }, "\u21b3"), r.label);
          else if (!r.titled) name = h("span", { className: "nonsess" }, r.label);
          else name = r.label;
          return h("tr", { key: r.key, className: r.component ? "comp" : "" },
            h("td", { className: "name", title: r.label }, name),
            h("td", { className: "act" }, r.active),
            h("td", { className: "num" }, n1(r.total)),
            h("td", { className: "num" }, r.pct.toFixed(1) + "%"),
            h("td", { className: "bar" }, h("div", { className: "cu-bar" }, r.segs.map((s, i) => {
              const pct = r.total ? (s.credits / r.total) * 100 : 0;
              return h("span", { key: i, style: { width: pct + "%", background: colorOf(s.slot) }, title: `${s.name}: ${n1(s.credits)} (${pct.toFixed(0)}%)` });
            }))));
        })))));
}

const errText = (e) => String((e && e.body) || (e && e.message) || e);
const jsonErr = (e) => { const t = errText(e); try { return JSON.parse(t).error || t; } catch { return t; } };

function CopyRow({ label, value }) {
  const [done, setDone] = useState(false);
  const copy = () => {
    const ok = () => { setDone(true); setTimeout(() => setDone(false), 1500); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(value).then(ok, () => {});
  };
  return h("div", { className: "cu-kv" },
    h("span", { className: "k" }, label), h("code", null, value),
    h(Btn, { onClick: copy, "aria-label": STR.nodes.copy + " " + label }, done ? STR.nodes.copied : STR.nodes.copy));
}

function SharePanel({ share, stopSharing }) {
  const S = STR.nodes, t = share.tailnet || {};
  const peers = (t.peers || []).map((p) => S.lastSeen.replace("{addr}", p.addr).replace("{when}", p.last)).join("; ");
  return h("div", { className: "cu-share", "data-testid": "cu-share" },
    t.listening
      ? h(Fragment, null,
          h("div", null, S.shareBody),
          h(CopyRow, { label: S.shareUrl, value: t.url }),
          h(CopyRow, { label: S.shareToken, value: share.token }),
          h("div", { className: t.persistent ? "" : "cu-note" }, t.persistent ? S.persistent.replace("{peers}", peers || "an instance") : S.waiting))
      : !t.error ? h("div", { className: "cu-note" }, S.stopped)
      : h(Fragment, null,
          h("div", { className: "cu-warn" }, S.noTailnet.replace("{why}", t.error).replace("{port}", String(share.port))),
          h(CopyRow, { label: S.shareToken, value: share.token })),
    t.persistent && h("div", null, h(Btn, { onClick: stopSharing }, S.stop)));
}

// Instance picker: this instance is always included; any saved peer can be ticked on. Selection lives
// in the page (a reload goes back to this instance only). Peers are saved by the backend.
function NodeBar({ api, nodes, sel, setSel, reload, info }) {
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState({ name: "", url: "", token: "" });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);
  const [share, setShare] = useState(null);   // null = hidden, object = shown
  const S = STR.nodes;
  const set = (k) => (e) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const toggle = (id) => setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
  const save = (e) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true); setErr(null);
    api.post(`${BASE}/peers`, form)
      .then((p) => { setForm({ name: "", url: "", token: "" }); setAdding(false); setSel((s) => new Set(s).add(p.id)); return reload(); })
      .catch((x) => setErr(jsonErr(x)))
      .finally(() => setBusy(false));
  };
  const remove = (p) => {
    api.del(`${BASE}/peers/${p.id}`)
      .then(() => { setSel((s) => { const n = new Set(s); n.delete(p.id); return n; }); return reload(); })
      .catch((x) => setErr(jsonErr(x)));
  };
  const toggleShare = () => {
    if (share) {
      setShare(null);
      return api.post(`${BASE}/share/close`).then(reload).catch(() => {});
    }
    api.get(`${BASE}/share`).then(setShare).catch((x) => setErr(jsonErr(x)));
  };
  // While the panel is open: heartbeat (the backend stops an ephemeral listener after 60s without one)
  // and pick up a peer connecting. Closing it, or leaving the page, tells the backend.
  const open = share != null;
  useEffect(() => {
    if (!open) return undefined;
    const t = setInterval(() => api.get(`${BASE}/share/status`).then((v) => setShare((cur) => (cur ? v : cur))).catch(() => {}), 10000);
    return () => clearInterval(t);
  }, [open]);
  const openRef = useRef(false);
  openRef.current = open;
  useEffect(() => () => { if (openRef.current) api.post(`${BASE}/share/close`).catch(() => {}); }, []);
  const stopSharing = () => api.post(`${BASE}/share/stop`).then((v) => { setShare(v); return reload(); }).catch((x) => setErr(jsonErr(x)));
  const sharingOn = nodes && nodes.sharing && nodes.sharing.persistent;
  const failed = (info || []).filter((n) => !n.ok);
  const zones = [...new Set((info || []).filter((n) => n.ok && n.tz).map((n) => n.tz))];
  return h("div", { style: { display: "flex", flexDirection: "column", gap: 8 }, "data-testid": "cu-nodes" },
    h("div", { className: "cu-nodes", role: "group", "aria-label": S.pickerLabel },
      h("span", { className: "cu-lab" }, S.label),
      h("div", { className: "cu-peers" },
      h("span", { className: "cu-chip cu-self", title: S.local },
        nodes ? nodes.local.name : "\u2026", h("span", { className: "cu-note" }, "(" + S.local + ")")),
      nodes && nodes.peers.map((p) => h("span", { key: p.id, className: "cu-chip", role: "checkbox", "aria-checked": sel.has(p.id), tabIndex: 0, title: p.url,
        onClick: () => toggle(p.id),
        onKeyDown: (e) => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); toggle(p.id); } } },
        (sel.has(p.id) ? "\u2713 " : "") + p.name,
        h("button", { type: "button", className: "cu-x", "aria-label": S.remove + p.name, title: S.remove + p.name,
          onClick: (e) => { e.stopPropagation(); remove(p); } }, "\u00d7"))),
      ),
      h("div", { className: "cu-acts" },
      h(Btn, { onClick: () => { setAdding(!adding); setErr(null); } }, adding ? S.cancel : "+ " + S.add),
      h(Btn, { onClick: toggleShare }, share ? S.shareHide : sharingOn ? S.shareOn : S.share))),
    adding && h("form", { className: "cu-form", onSubmit: save },
      h("div", { className: "cu-note" }, S.addHint),
      h("label", null, S.name, h("input", { value: form.name, onChange: set("name"), placeholder: S.namePh, maxLength: 40, required: true })),
      h("label", null, S.url, h("input", { value: form.url, onChange: set("url"), placeholder: S.urlPh, required: true, inputMode: "url", autoComplete: "off" })),
      h("label", null, S.token, h("input", { value: form.token, onChange: set("token"), placeholder: S.tokenPh, required: true, type: "password", autoComplete: "off" })),
      h("div", { className: "cu-row" }, h(Btn, { primary: true, type: "submit", disabled: busy }, busy ? S.saving : S.save))),
    share && h(SharePanel, { share, stopSharing }),
    err && h("div", { className: "cu-err" }, err),
    failed.map((n) => h("div", { key: n.id, className: "cu-warn" }, S.failed.replace("{name}", n.name) + n.error)),
    zones.length > 1 && h("div", { className: "cu-note" }, S.tzDiffer.replace("{zones}", zones.join(", "))));
}

const query = (req, extra) => `${BASE}/data?range=${req.level}` + (req.start ? `&start=${req.start}` : "") + (extra || "");

export default function CreditUsage() {
  const api = useAppApi();
  // req.start null = the current period of that level (the server knows today in the host zone).
  const [req, setReq] = useState({ level: "month", start: null });
  const [state, setState] = useState({ loading: true });
  const [more, setMore] = useState({ rows: [], next: undefined, busy: false, error: null });
  const [off, setOff] = useState({});
  const [nodes, setNodes] = useState(null);         // { local, peers } from GET /nodes
  const [sel, setSel] = useState(() => new Set());  // selected peer ids; this instance is always included
  const [nodesErr, setNodesErr] = useState(null);
  const loadNodes = () => api.get(`${BASE}/nodes`).then((n) => { setNodes(n); setNodesErr(null); })
    .catch((e) => setNodesErr(String((e && e.body) || (e && e.message) || e)));
  useEffect(() => { loadNodes(); }, []);
  // Only peers that still exist are sent; the key changes the request, so toggling reloads the page.
  const peerIds = nodes ? nodes.peers.filter((p) => sel.has(p.id)).map((p) => p.id).sort() : [];
  const nodesKey = peerIds.join(",");
  const nodesQ = nodesKey ? `&nodes=local,${nodesKey}` : "";

  const seq = useRef(0);  // bumped whenever the request changes; a late "Load more" for an older one is dropped

  useEffect(() => {
    let live = true;
    seq.current += 1;
    setMore({ rows: [], next: undefined, busy: false, error: null });
    setState((s) => ({ ...s, loading: true, error: null }));
    api.get(query(req, nodesQ))
      .then((data) => { if (live) setState({ data }); })
      .catch((e) => live && setState({ error: String((e && e.body) || (e && e.message) || e) }));
    return () => { live = false; };
  }, [req.level, req.start, nodesKey]);

  const d = state.data;
  const level = d ? d.range : req.level;
  const res = d ? d.resolution : "day";
  const curId = d ? pid(level, d.start) : req.start;
  const isLatest = d ? curId === d.latest : req.start == null;
  const toggle = (chart) => (name) => setOff((o) => {
    const s = new Set(o[chart] || []);
    s.has(name) ? s.delete(name) : s.add(name);
    return { ...o, [chart]: s };
  });
  const none = useMemo(() => new Set(), []);
  const stats = useMemo(() => {
    if (!d) return null;
    const agent = d.charts.find((c) => c.name === "agent");
    const slots = agent.categories.reduce((a, c) => a.map((v, i) => v + (c.values[i] || 0)), d.keys.map(() => 0));
    const peak = Math.max(0, ...slots);
    return { avg: d.active ? d.total / d.active : 0, peak, peakAt: peak > 0 ? slotName(d.resolution, d.keys[slots.indexOf(peak)]) : "" };
  }, [d]);
  // Spend by instance: only when more than one instance contributed. Slots follow the order of d.nodes.
  const instanceChart = d && d.merged ? {
    name: STR.instanceChart,
    categories: d.nodes.filter((n) => n.ok).map((n, i) => ({ name: n.name, slot: i % SLOTS.length, total: n.total })),
  } : null;
  const agentChart = d && d.charts.find((c) => c.name === "agent");
  const agentItems = d ? (d.agent_order || []).map((name) => {
    const c = agentChart && agentChart.categories.find((k) => k.name === name);
    return { name, slot: c ? c.slot : -1 };
  }) : [];

  const go = (level2, start) => setReq({ level: level2, start });
  // Switching level keeps your place: the viewed period's first day (never before the first ledger day).
  const switchLevel = (lv) => {
    if (lv === level) return;
    if (!d || isLatest) return go(lv, null);
    const anchor = d.first_day && d.start < d.first_day ? d.first_day : d.start;
    go(lv, pid(lv, anchor));
  };
  const step = (dir) => go(level, shiftId(level, curId, dir));
  const atFirst = !d || curId <= d.earliest;

  // Click-through: a year's month bar opens that month; a month's day bar opens the week holding it.
  const clickThrough = !d ? null : level === "year" ? (i) => go("month", d.keys[i])
    : level === "month" ? (i) => {
      const wk = mondayOf(d.keys[i]);
      const lo = pid("week", d.first_day || d.keys[i]);
      go("week", wk < lo ? lo : wk);
    } : null;
  const first = d && d.first_day;
  const canClick = !d ? null : level === "year"
    ? (i) => d.keys[i] <= d.today.slice(0, 7) && (!first || d.keys[i] >= first.slice(0, 7))
    : (i) => d.keys[i] <= d.today && (!first || d.keys[i] >= first);

  const rows = d ? [...d.sessions, ...more.rows.filter((r) => !d.sessions.some((x) => x.key === r.key))] : [];
  const next = more.next !== undefined ? more.next : d ? d.sessions_next : null;
  const loadMore = () => {
    if (state.loading || more.busy) return;
    const mine = seq.current;
    const current = () => seq.current === mine;
    setMore((m) => ({ ...m, busy: true, error: null }));
    api.get(query(req, `${nodesQ}&sessions_offset=${next}`))
      .then((p) => current() && setMore((m) => ({ rows: [...m.rows, ...p.sessions], next: p.sessions_next, busy: false, error: null })))
      .catch((e) => current() && setMore((m) => ({ ...m, busy: false, error: String((e && e.body) || (e && e.message) || e) })));
  };

  const title = STR.app + " \u2014 " + (d ? periodTitle(level, d.start, d.end) : "");
  const nav = h("div", { className: "cu-nav" },
    h("div", { className: "cu-seg", role: "group", "aria-label": STR.levelPicker },
      LEVELS.map((lv) => h(Btn, { key: lv, primary: lv === level, "aria-pressed": lv === level, onClick: () => switchLevel(lv) }, STR.levels[lv]))),
    h("div", { className: "cu-arrows" },
      h(Btn, { title: STR.prev[level], "aria-label": STR.prev[level], disabled: atFirst, onClick: () => step(-1) }, "\u2190"),
      h(Btn, { title: STR.next[level], "aria-label": STR.next[level], disabled: isLatest, onClick: () => step(1) }, "\u2192")));

  return h("div", { className: "cu-wrap" },
    h("style", null, CSS),
    h("div", { className: "cu-bar-top", "data-testid": "cu-bar" },
      h("div", { className: "cu-title" }, title), nav),
    h("div", { className: "cu-intro" },
      h("span", null,
        (d && d.merged ? STR.introMerged : STR.intro) + (d && d.tz ? " " + STR.zoneNote.replace("{tz}", d.tz) : "")),
      h(Btn, { disabled: isLatest, onClick: () => go(level, null) }, STR.thisPeriod[level])),
    nodesErr && h("div", { className: "cu-err" }, STR.nodes.unreadable + nodesErr),
    h(NodeBar, { api, nodes, sel, setSel, reload: loadNodes, info: d && d.nodes }),
    state.error && h(Card, null, h("div", { style: { color: "var(--danger)" } }, STR.loadError + state.error)),
    !d && !state.error && h(Card, null, h(ContentSkeleton, { rows: 6 })),
    d && h("div", { style: { display: "flex", flexDirection: "column", gap: 16, opacity: state.loading ? 0.6 : 1 } },
      h("div", { className: "cu-stats" },
        h(StatCard, { label: STR.creditsThis[level], value: n2(d.total), accent: true }),
        h(StatCard, { label: STR.activeDays, value: `${d.active} of ${d.ndays}` }),
        h(StatCard, { label: STR.avgPerActive, value: n1(stats.avg) }),
        h(StatCard, { label: STR.busiest[level], value: stats.peak ? `${n1(stats.peak)} (${stats.peakAt})` : STR.none })),
      h(Card, null,
        h(CardTitle, null, STR.glance[level]),
        h("div", { className: "cu-lab" }, STR.glanceSub[level] + STR.glanceTail),
        h("div", { className: "cu-pies" }, [...d.charts, ...(instanceChart ? [instanceChart] : [])].map((c) =>
          h(Pie, { key: c.name, chart: c, level, off: off[c.name] || none, onToggle: toggle(c.name) })))),
      d.charts.map((c) => {
        const [ttl, sub, what] = STR.sections[c.name] || [c.name, "", c.name];
        return h(Card, { key: c.name },
          h(CardTitle, null, sub ? `${ttl} \u2014 ${sub}` : ttl),
          h("div", { className: "cu-lab" }, STR.perSlot[res] + STR.stackedBy + what + STR.cumulativeNote),
          h(Legend, { items: c.categories, off: off[c.name] || none, onToggle: toggle(c.name) }),
          h(BarChart, { keys: d.keys, res, cats: c.categories, cumulative: d.cumulative, off: off[c.name] || none,
            onBarClick: clickThrough, canClick }));
      }),
      h(Card, null,
        h(CardTitle, null, STR.sessTitle[level]),
        h("div", { className: "cu-lab" }, STR.sessBlurb + (level === "year" ? STR.sessBlurbYear : "")),
        h(SessionTable, { rows, agentItems, level }),
        (d.sessions_total > PAGE_MIN(d) || next != null) && h("div", { className: "cu-more" },
          h("span", null, STR.showing + rows.length + STR.of + d.sessions_total),
          next != null && h(Btn, { disabled: more.busy || state.loading, onClick: loadMore }, more.busy ? STR.loadingMore : STR.loadMore),
          more.error && h("span", { style: { color: "var(--danger)" } }, STR.loadFail + more.error)))));
}

// "showing N of M" appears once the table is longer than one page.
function PAGE_MIN(d) { return d.sessions_limit || 100; }
