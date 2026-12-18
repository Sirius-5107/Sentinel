"use strict";

const byId = (id) => document.getElementById(id);
const filters = byId("quant-filters");
const chart = byId("quant-chart");
const status = byId("quant-status");
const error = byId("quant-error");
const results = byId("quant-results");
const download = byId("quant-download");
const percent = (value) => value === null ? "—" : `${value > 0 ? "+" : ""}${value.toFixed(2)}%`;
const points = (value) => value === null ? "—" : `${value > 0 ? "+" : ""}${value.toFixed(2)} pp`;
const close = (value) => value === null ? "—" : value.toLocaleString(undefined, { maximumFractionDigits: 6 });
const releaseTime = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium", timeStyle: "short", timeZone: "America/New_York",
});
const descriptions = {
  release: "From the previous close to the first close after release. Includes trading before the announcement.",
  "full-1": "From the close before the first session that opens after release to that session’s close. Includes the overnight move.",
  "full-5": "From the close before the first session that opens after release to the end of the fifth full session.",
};
let pending;
let meetingButtons = [];

function input(label, value) {
  const item = document.createElement("div");
  const term = document.createElement("dt");
  const detail = document.createElement("dd");
  term.textContent = label;
  detail.textContent = value;
  item.append(term, detail);
  return item;
}

function inspect(report, index, moveFocus = false) {
  const row = report.rows[index];
  if (!row) return;
  meetingButtons.forEach((button, position) => button.setAttribute("aria-pressed", position === index));
  byId("quant-release").textContent = `${releaseTime.format(new Date(row.released_et))} ET · ${row.released_utc.slice(11, 16)} UTC`;
  const inputs = [input("Baseline session", row.baseline_session), input("End session", row.end_session)];
  if (report.prices?.show_closes) {
    inputs.push(input("Baseline close", close(row.baseline_close)), input("End close", close(row.end_close)));
  }
  if (report.ticker === "QQQ") inputs.push(input("SPY return", percent(row.spy_return_pct)));
  byId("quant-inputs").replaceChildren(...inputs);
  byId("quant-exclusion").textContent = row.exclusion || row.benchmark_exclusion || "";
  byId("quant-statement").href = row.statement_url;
  if (moveFocus && window.matchMedia("(max-width: 760px)").matches) {
    const title = byId("quant-evidence-title");
    title.tabIndex = -1;
    title.focus();
  }
}

function renderRows(report) {
  const tbody = byId("quant-rows");
  tbody.replaceChildren();
  byId("spy-header").hidden = report.ticker !== "QQQ";
  meetingButtons = report.rows.map((row, index) => {
    const line = tbody.insertRow();
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = row.released_et.slice(0, 10);
    button.setAttribute("aria-controls", "quant-evidence-title");
    button.addEventListener("click", () => inspect(report, index, true));
    line.insertCell().append(button);
    line.insertCell().textContent = row.exclusion ? "Excluded" : percent(row.return_pct);
    if (report.ticker === "QQQ") line.insertCell().textContent = points(row.excess_vs_spy_pp);
    return button;
  });
  inspect(report, Math.max(0, report.rows.findLastIndex((row) => !row.exclusion)));
}

async function renderChart(report) {
  const panel = byId("quant-plot");
  panel.hidden = !report.included || !window.Plotly;
  if (panel.hidden) return;
  const included = report.rows.flatMap((row, index) => row.exclusion ? [] : [{ row, index }]);
  await Plotly.react(chart, [{
    type: "scatter", mode: "markers",
    x: included.map(({ row }) => row.released_et.slice(0, 10)),
    y: included.map(({ row }) => row.return_pct),
    customdata: included.map(({ index }) => index),
    marker: { size: 10, color: included.map(({ row }) => row.return_pct >= 0 ? "#236a51" : "#a24b38") },
    hovertemplate: "%{x|%b %d, %Y}<br>%{y:+.2f}%<extra></extra>",
  }], {
    font: { family: "Instrument Sans, system-ui", color: "#57665d" },
    paper_bgcolor: "transparent", plot_bgcolor: "transparent",
    margin: { t: 10, r: 15, b: 32, l: 49 },
    xaxis: { type: "date", nticks: chart.clientWidth < 520 ? 4 : 8, gridcolor: "#edf0e9", fixedrange: true },
    yaxis: { ticksuffix: "%", gridcolor: "#edf0e9", zerolinecolor: "#9cab9e", fixedrange: true },
  }, { responsive: true, displayModeBar: false });
  chart.removeAllListeners("plotly_click");
  chart.on("plotly_click", ({ points: selected }) => inspect(report, selected[0].customdata));
}

function renderStatus(report) {
  status.replaceChildren();
  status.toggleAttribute("data-emphasis", report.dataset === "demo" || !report.prices);
  if (report.dataset === "demo") {
    status.textContent = "Synthetic demo. Prices and returns are fictional. Fed statements are genuine.";
  } else if (!report.prices) {
    status.textContent = "No historical prices loaded. Import an adjusted-close snapshot to calculate returns.";
    const demo = document.createElement("button");
    demo.type = "button";
    demo.textContent = "Open synthetic demo";
    demo.addEventListener("click", () => {
      filters.elements.dataset.value = "demo";
      refresh();
    });
    status.append(demo);
  } else {
    status.textContent = report.included ? "" : "No meetings have both required closes for this selection.";
  }
  status.hidden = !status.textContent;
}

async function refresh() {
  pending?.abort();
  const request = new AbortController();
  pending = request;
  const params = new URLSearchParams([...new FormData(filters)].filter(([, value]) => value));
  history.replaceState(null, "", `?${params}`);
  byId("window-description").textContent = descriptions[params.get("horizon")];
  status.hidden = false;
  status.removeAttribute("data-emphasis");
  status.textContent = "Loading the study…";
  error.hidden = true;
  results.hidden = true;
  download.hidden = true;
  try {
    const response = await fetch(`./quant/study?${params}`, { signal: request.signal });
    if (!response.ok) throw new Error(`Could not load the study (HTTP ${response.status}).`);
    const report = await response.json();
    if (request.signal.aborted) return;
    renderStatus(report);
    byId("quant-median").textContent = percent(report.median_pct);
    byId("quant-iqr").textContent = report.q1_pct === null ? "—" : `${percent(report.q1_pct)} to ${percent(report.q3_pct)}`;
    byId("quant-count").textContent = `${report.included} / ${report.eligible}`;
    byId("quant-source").textContent = report.prices ? `${report.prices.source} · ${report.prices.adjustment}` : "Price snapshot unavailable.";
    byId("quant-version").textContent = `Calendar: ${report.calendar} · Event manifest: ${report.manifest_sha256}${report.prices ? ` · Price snapshot: ${report.prices.id}` : ""}`;
    renderRows(report);
    results.hidden = false;
    if (report.prices) {
      params.set("snapshot_id", report.prices.id);
      download.href = `./quant/study.csv?${params}`;
      download.hidden = false;
    }
    try { await renderChart(report); } catch { byId("quant-plot").hidden = true; }
  } catch (failure) {
    if (request.signal.aborted) return;
    status.hidden = true;
    error.textContent = failure.message;
    error.hidden = false;
  }
}

const initial = new URLSearchParams(location.search);
for (const field of filters.querySelectorAll("select")) {
  if ([...field.options].some(({ value }) => value === initial.get(field.name))) field.value = initial.get(field.name);
}
filters.addEventListener("submit", (event) => event.preventDefault());
filters.addEventListener("change", refresh);
refresh();
