// Credit Spend Reporting page. Plain ESM, no build step: react, the app SDK and its
// ui components come from the dashboard import map. The backend returns JSON
// (GET /api/data); every chart is inline SVG coloured from the host theme tokens.
import { createElement as h, Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useAppApi } from "@kirocrew/app-sdk";
import { Card, CardTitle, Btn, StatCard, ContentSkeleton } from "@kirocrew/app-sdk/ui";

const BASE = "/apps/credit-usage-app/api";
const EARLIEST = "2026-02";
const pad = (n) => String(n).padStart(2, "0");
const fmtYM = (y, m) => `${y}-${pad(m)}`;
const curYM = () => { const d = new Date(); return fmtYM(d.getFullYear(), d.getMonth() + 1); };
const shift = (ym, d) => {
  let y = +ym.slice(0, 4), m = +ym.slice(5) + d;
  while (m < 1) { m += 12; y -= 1; }
  while (m > 12) { m -= 12; y += 1; }
  return fmtYM(y, m);
};
const monthLabel = (ym) => new Date(+ym.slice(0, 4), +ym.slice(5) - 1, 1)
  .toLocaleString(undefined, { month: "long", year: "numeric" });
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
.cu-legend.col{flex-direction:column;flex-wrap:nowrap;gap:4px;width:100%;margin-top:8px}
.cu-it{display:inline-flex;align-items:center;gap:8px;cursor:pointer;background:none;border:0;padding:0;font:inherit;color:inherit;text-align:left}
.cu-it.off .t{text-decoration:line-through;opacity:.5}
.cu-sw{width:14px;height:14px;border-radius:2px;flex:none;display:inline-block}
.cu-chart{position:relative;width:100%}
.cu-chart svg{display:block;width:100%}
.cu-axis{fill:var(--muted);font-size:12px}
.cu-grid{stroke:var(--border);stroke-width:1}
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
.cu-nav{display:flex;align-items:center;gap:8px;flex:none;margin-left:auto}
.cu-intro{display:flex;align-items:center;justify-content:space-between;gap:12px;color:var(--muted);font-size:14px}
.cu-intro span{min-width:0}
.cu-intro button{flex:none}
.cu-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px}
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

function Pie({ chart, off, onToggle }) {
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
    h("div", { className: "cu-lab" }, "by " + chart.name),
    h("svg", { viewBox: "0 0 260 260", width: 260, height: 260, role: "img", "aria-label": `Share of the month's credits by ${chart.name}` },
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

// Stacked daily bars (left axis) plus the running cumulative line (right axis) on a
// continuous calendar axis: a day with no spend is an empty column, not a missing one.
function BarChart({ labels, cats, cumulative, off }) {
  const ref = useRef(null);
  const W = useWidth(ref);
  const [hover, setHover] = useState(null);
  const H = 360, m = { t: 10, r: 60, b: 48, l: 56 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const vis = cats.filter((c) => !off.has(c.name));
  const n = labels.length;
  const daily = labels.map((_, i) => vis.reduce((a, c) => a + (c.values[i] || 0), 0));
  const yMax = niceMax(Math.max(0, ...daily));
  const y1Max = niceMax(Math.max(0, ...cumulative.filter((v) => v != null)));
  const y = (v) => m.t + ih - (v / yMax) * ih;
  const y1 = (v) => m.t + ih - (v / y1Max) * ih;
  const step = iw / n, bw = Math.max(1, step * 0.8);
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
  return h("div", { className: "cu-chart", ref },
    h("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img", onMouseLeave: () => setHover(null) },
      ticks.map((t) => h("g", { key: t },
        h("line", { className: "cu-grid", x1: m.l, x2: m.l + iw, y1: y(yMax * t), y2: y(yMax * t) }),
        h("text", { className: "cu-axis", x: m.l - 6, y: y(yMax * t) + 4, textAnchor: "end" }, tickLabel(yMax * t)),
        h("text", { className: "cu-axis", x: m.l + iw + 6, y: y1(y1Max * t) + 4, style: { fill: "var(--text-strong)" } }, tickLabel(y1Max * t)))),
      bars,
      h("polyline", { points: line, fill: "none", stroke: "var(--text-strong)", strokeWidth: 2.5, strokeLinejoin: "round" }),
      labels.map((l, i) => h("text", { key: l, className: "cu-axis", textAnchor: "end",
        transform: `translate(${x(i) + step / 2 + 4},${m.t + ih + 8}) rotate(-90)`, dominantBaseline: "middle", style: { fontSize: 11 } }, l)),
      h("text", { className: "cu-axis", transform: `translate(12,${m.t + ih / 2}) rotate(-90)`, textAnchor: "middle" }, "credits/day"),
      h("text", { className: "cu-axis", transform: `translate(${W - 8},${m.t + ih / 2}) rotate(90)`, textAnchor: "middle", style: { fill: "var(--text-strong)" } }, "cumulative"),
      labels.map((l, i) => h("rect", { key: "hit" + l, x: x(i), y: m.t, width: step, height: ih, fill: "transparent", onMouseEnter: () => setHover(i) })),
      hover != null && h("rect", { x: x(hover), y: m.t, width: step, height: ih, fill: "var(--text)", opacity: 0.08, pointerEvents: "none" })),
    hover != null && h("div", { className: "cu-tip", style: { left: tipLeft } },
      h("b", null, labels[hover]),
      vis.filter((c) => (c.values[hover] || 0) > 0).map((c) => h("div", { key: c.name, style: { display: "flex", gap: 8, alignItems: "center" } },
        h("span", { className: "cu-sw", style: { background: colorOf(c.slot), width: 10, height: 10 } }), c.name + ": " + n2(c.values[hover]))),
      h("div", null, "day total: " + n2(daily[hover])),
      cumulative[hover] != null && h("div", null, "cumulative: " + n2(cumulative[hover]))));
}

const SECTIONS = {
  agent: ["By agent", "who spent it", "credits per day, stacked by agent"],
  surface: ["By surface", "where it ran", "credits per day, stacked by surface"],
  model: ["By model", "", "credits per day, stacked by model (blank/auto = server-side dynamic selection)"],
  user: ["By user", "who asked for it", "credits per day, stacked by initiating user (scheduled = cron, system = background housekeeping, unknown = no durable signal; children inherit their creator's user)"],
};

function SessionTable({ rows, agentItems }) {
  const how = { fork: "forked from", worker: "dispatched by", workflow: "workflow run launched by" };
  return h(Fragment, null,
    h(Legend, { items: agentItems }),
    h("div", { style: { overflowX: "auto", marginTop: 8 } },
      h("table", { className: "cu-tbl" },
        h("thead", null, h("tr", null,
          h("th", null, "Session"), h("th", null, "Active"), h("th", { className: "num" }, "Credits"),
          h("th", { className: "num" }, "% mo."), h("th", { className: "bar" }, "Spend by agent"))),
        h("tbody", null, rows.map((r) => {
          const pad = { paddingLeft: r.depth * 14 };
          let name;
          if (r.emoji) name = h("span", { style: { fontWeight: 700 } }, h("span", { className: "cond", title: "conductor" }, r.emoji), r.label);
          else if (r.component) name = h("span", { style: { ...pad, display: "inline-block" } },
            h("span", { className: "cu-sw", style: { width: 10, height: 10, marginRight: 6, background: colorOf(r.slot) }, title: "bar colour in the effort row" }), r.label);
          else if (r.depth) name = h("span", { style: { ...pad, display: "inline-block" } },
            h("span", { className: "mark", title: (how[r.link] || "nested under") + " the session above" }, "\u21b3"), r.label);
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

export default function CreditUsage() {
  const api = useAppApi();
  const [month, setMonth] = useState(curYM());
  const [state, setState] = useState({ loading: true });
  const [off, setOff] = useState({});
  const latest = curYM();

  useEffect(() => {
    let live = true;
    setState((s) => ({ ...s, loading: true, error: null }));
    api.get(`${BASE}/data?month=${month}`)
      .then((data) => live && setState({ data }))
      .catch((e) => live && setState({ error: String((e && e.body) || (e && e.message) || e) }));
    return () => { live = false; };
  }, [month]);

  const d = state.data;
  const toggle = (chart) => (name) => setOff((o) => {
    const s = new Set(o[chart] || []);
    s.has(name) ? s.delete(name) : s.add(name);
    return { ...o, [chart]: s };
  });
  const none = useMemo(() => new Set(), []);
  const stats = useMemo(() => {
    if (!d) return null;
    const daily = d.charts.find((c) => c.name === "agent").categories.reduce((a, c) => a.map((v, i) => v + (c.values[i] || 0)), d.labels.map(() => 0));
    const peak = Math.max(0, ...daily);
    return { avg: d.active ? d.total / d.active : 0, peak, peakDay: peak > 0 ? d.labels[daily.indexOf(peak)] : "" };
  }, [d]);
  const agentChart = d && d.charts.find((c) => c.name === "agent");
  const agentItems = d ? (d.agent_order || []).map((name) => {
    const c = agentChart && agentChart.categories.find((k) => k.name === name);
    return { name, slot: c ? c.slot : -1 };
  }) : [];

  const nav = h("div", { className: "cu-nav" },
    h(Btn, { title: "Previous month", "aria-label": "Previous month", disabled: month <= EARLIEST, onClick: () => setMonth(shift(month, -1)) }, "\u2190"),
    h(Btn, { title: "Next month", "aria-label": "Next month", disabled: month >= latest, onClick: () => setMonth(shift(month, 1)) }, "\u2192"));

  return h("div", { className: "cu-wrap" },
    h("style", null, CSS),
    h("div", { className: "cu-bar-top", "data-testid": "cu-bar" },
      h("div", { className: "cu-title" }, "Credit Spend Reporting \u2014 " + monthLabel(month)), nav),
    h("div", { className: "cu-intro" },
      h("span", null, "Credit spend recorded by this gateway only; excludes IDE, CLI and web use."),
      h(Btn, { disabled: month === latest, onClick: () => setMonth(latest) }, "This month")),
    state.error && h(Card, null, h("div", { style: { color: "var(--danger)" } }, "Could not load the report: " + state.error)),
    !d && !state.error && h(Card, null, h(ContentSkeleton, { rows: 6 })),
    d && h("div", { style: { display: "flex", flexDirection: "column", gap: 16, opacity: state.loading ? 0.6 : 1 } },
      h("div", { className: "cu-stats" },
        h(StatCard, { label: "Credits this month", value: n2(d.total), accent: true }),
        h(StatCard, { label: "Active days", value: `${d.active} of ${d.ndays}` }),
        h(StatCard, { label: "Average per active day", value: n1(stats.avg) }),
        h(StatCard, { label: "Busiest day", value: stats.peak ? `${n1(stats.peak)} (${stats.peakDay})` : "none" })),
      h(Card, null,
        h(CardTitle, null, "Month at a glance"),
        h("div", { className: "cu-lab" }, "share of the month's credits; slice colours match the bar charts below"),
        h("div", { className: "cu-pies" }, d.charts.map((c) =>
          h(Pie, { key: c.name, chart: c, off: off[c.name] || none, onToggle: toggle(c.name) })))),
      d.charts.map((c) => {
        const [title, sub, blurb] = SECTIONS[c.name] || [c.name, "", ""];
        return h(Card, { key: c.name },
          h(CardTitle, null, sub ? `${title} \u2014 ${sub}` : title),
          h("div", { className: "cu-lab" }, blurb + "; line = running cumulative total (right axis)"),
          h(Legend, { items: c.categories, off: off[c.name] || none, onToggle: toggle(c.name) }),
          h(BarChart, { labels: d.labels, cats: c.categories, cumulative: d.cumulative, off: off[c.name] || none }));
      }),
      h(Card, null,
        h(CardTitle, null, "By session \u2014 which conversation"),
        h("div", { className: "cu-lab" }, "one row per conversation; subagents are chained into the session that spawned them. The bar splits each session's spend by agent (same colours as the by-agent chart)."),
        h(SessionTable, { rows: d.sessions, agentItems }))));
}
