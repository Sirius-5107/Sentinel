"use strict";

const $ = (key) => document.getElementById(key);
const form = $("study-filters");
const chart = $("study-chart");
const series = $("study-series");
const eventSelect = $("study-event");
const status = $("study-status");
const download = $("study-download");
const sheet = $("study-sheet");
const mobile = matchMedia("(max-width: 760px)");
const titles = {
  us2y: "US 2-year yield", us10y: "US 10-year yield", "2s10s": "US 10Y minus 2Y",
  usdinr: "USD/INR Mumbai fixing", "usdinr-ny": "USD/INR New York noon", nifty50: "Nifty 50 Total Return", brent: "Brent spot", nvda: "NVIDIA",
  soxx: "SOXX semiconductors", qqq: "QQQ Nasdaq-100", "hy-oas": "US high-yield spread",
  "hy-cmdi": "High-yield market distress",
  bdc: "BDC market proxy", "non-accrual": "BDC non-accruals", "realized-pnl": "BDC net realized gain or loss",
};
const defaults = { rates: "fomc", india: "fomc", ai: "earnings", credit: "filings" };
let request;
let current;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function formatted(value, unit) {
  if (value === null) return "Unavailable";
  const rounded = Math.abs(value) < .005 ? 0 : value;
  return `${rounded > 0 ? "+" : ""}${rounded.toFixed(2)}${unit === "%" ? "%" : ` ${unit}`}`;
}

const releaseDate = (row) => row.event.released_at.slice(0, 10);
const stepText = (day, time) => time ? `${day} at ${time.slice(11, 16)} (${time.slice(19)})` : day || "Unavailable";

function sourceLink(url, title) {
  const link = element("a", title);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function inspect() {
  const row = current?.rows[Number(eventSelect.value)];
  if (!row) return;
  $("study-evidence-title").textContent = row.event.title;
  $("study-release-time").textContent = new Date(row.event.released_at).toISOString().replace("T", " ").slice(0, 16) + " UTC";
  $("study-release-source").href = row.event.source_url;
  $("study-release-detail").textContent = row.event.detail;
  $("study-release-detail").hidden = !row.event.detail;
  const parts = row.measures.map((move) => {
    const item = element("article", undefined, "research-measure");
    const heading = element("div", undefined, "research-measure-heading");
    heading.append(element("h3", move.title), element("strong", formatted(move.change, move.unit)));
    item.append(heading);
    if (move.baseline || move.endpoint) {
      const before = stepText(move.baseline, move.baseline_at);
      const after = stepText(move.endpoint, move.endpoint_at);
      const from = move.baseline_value === null ? "" : ` (${move.baseline_value} ${move.input_unit})`;
      const to = move.endpoint_value === null ? "" : ` (${move.endpoint_value} ${move.input_unit})`;
      item.append(element("p", `${before}${from} → ${after}${to}`));
    }
    if (move.exclusion) item.append(element("p", move.exclusion));
    item.append(element("p", move.convention));
    if (move.source_url) item.append(sourceLink(move.source_url, move.source));
    return item;
  });
  if (row.nvda_minus_soxx_pp !== null) parts.push(element("p", `NVIDIA vs SOXX ${formatted(row.nvda_minus_soxx_pp, "pp")}`));
  $("study-measures").replaceChildren(...parts);
  const selection = new URL(location.href);
  selection.searchParams.set("event", row.event.released_at);
  history.replaceState(null, "", selection);
}

function openEvidence() {
  if (!mobile.matches || sheet.open) return;
  sheet.append($("study-evidence"));
  sheet.showModal();
}

async function plot() {
  const selected = series.value;
  const points = current.rows.flatMap((row, index) => {
    const move = row.measures.find((item) => item.series === selected);
    return !move || move.change === null ? [] : [{ change: move.change, index, day: releaseDate(row), unit: move.unit }];
  });
  $("study-chart-panel").hidden = !window.Plotly;
  $("study-chart-title").textContent = titles[selected] || "Moves by release";
  if (!window.Plotly) return;
  if (!points.length) {
    if (chart.data) Plotly.purge(chart);
    chart.replaceChildren(element("p", "No eligible observations for this series.", "empty"));
    return;
  }
  if (!chart.data) chart.replaceChildren();
  const expected = current;
  const unit = points[0].unit;
  await Plotly.react(chart, [{
    type: "scatter", mode: "markers", x: points.map((point) => point.day),
    y: points.map((point) => point.change), customdata: points.map((point) => point.index),
    marker: { size: 10, color: points.map((point) => point.change >= 0 ? "#236a51" : "#a24b38") },
    hovertemplate: `%{x|%b %d, %Y}<br>%{y:+.2f} ${unit}<extra></extra>`,
  }], {
    font: { family: "Instrument Sans, system-ui", color: "#57665d" }, paper_bgcolor: "transparent", plot_bgcolor: "transparent",
    margin: { t: 10, r: 15, b: 32, l: 56 }, xaxis: { type: "date", fixedrange: true, nticks: 5, gridcolor: "#edf0e9" },
    yaxis: { ticksuffix: ` ${unit}`, fixedrange: true, gridcolor: "#edf0e9", zerolinecolor: "#9cab9e" },
  }, { responsive: true, displayModeBar: false });
  if (expected !== current) return;
  chart.removeAllListeners("plotly_click");
  chart.on("plotly_click", ({ points: [point] }) => {
    eventSelect.value = point.customdata;
    inspect();
    openEvidence();
  });
}

function render(report, params, wantedEvent) {
  current = report;
  const count = report.rows.length;
  status.textContent = count ? `${count} ${count === 1 ? "release" : "releases"} in this selection.` : "No timed releases in this selection. Import a sourced release catalogue or choose another family.";
  $("study-results").hidden = !count;
  if (!count) return;
  const cards = Object.entries(report.coverage);
  $("study-cards").replaceChildren(...cards.map(([key, coverage]) => {
    const card = element("div", undefined, "panel");
    card.append(element("h2", titles[key]), element("p", `${coverage} / ${count} reactions available`));
    return card;
  }));
  series.replaceChildren(...cards.map(([key]) => new Option(titles[key], key)));
  series.value = cards.find(([, coverage]) => coverage > 0)?.[0] || cards[0][0];
  eventSelect.replaceChildren(...report.rows.map((row, index) => new Option(`${releaseDate(row)} · ${row.event.title}`, index)));
  const index = report.rows.findIndex((row) => row.event.released_at === wantedEvent || releaseDate(row) === wantedEvent);
  eventSelect.value = index >= 0 ? index : count - 1;
  $("study-cohorts").hidden = !report.cohorts.some((cohort) => Object.values(cohort.samples).some(Boolean));
  $("study-cohort-list").replaceChildren(...report.cohorts.map((cohort) => element("li",
    `${cohort.label} · ${cohort.meetings} releases · ` + Object.keys(cohort.samples).map((key) =>
      `${titles[key]} median ${formatted(cohort.medians[key], "%")} (n=${cohort.samples[key]})`).join(" · ")
  )));
  params.set("snapshot_id", report.snapshot_id);
  download.href = `./research/study.csv?${params}`;
  download.hidden = false;
  $("study-snapshot").textContent = `Snapshot ${report.snapshot_id} · Event catalogue ${report.event_manifest_sha256}`;
  inspect();
  plot().catch(() => { $("study-chart-panel").hidden = true; });
}

async function refresh() {
  request?.abort();
  const controller = new AbortController();
  request = controller;
  const wantedEvent = new URLSearchParams(location.search).get("event");
  const params = new URLSearchParams([...new FormData(form)].filter(([, value]) => value));
  const pinned = new URLSearchParams(location.search).get("snapshot_id");
  if (pinned) params.set("snapshot_id", pinned);
  history.replaceState(null, "", `?${params}`);
  status.textContent = "Loading market observations…";
  $("study-results").hidden = true;
  $("study-error").hidden = true;
  download.hidden = true;
  try {
    const response = await fetch(`./research/study?${params}`, { signal: controller.signal });
    if (!response.ok) throw new Error(`The study returned HTTP ${response.status}.`);
    const report = await response.json();
    if (!controller.signal.aborted) render(report, params, wantedEvent);
  } catch (error) {
    if (controller.signal.aborted) return;
    status.textContent = "";
    $("study-error").textContent = error.message;
    $("study-error").hidden = false;
  }
}

async function start() {
  const initial = new URLSearchParams(location.search);
  const sourceNames = { treasury: "US Treasury", fomc: "Federal Reserve", "cpi-releases": "BLS releases", "cpi-schedule": "BLS calendar" };
  try {
    const response = await fetch("./research/status");
    if (!response.ok) throw new Error("Source status is unavailable.");
    const overview = await response.json();
    form.elements.year.append(...overview.years.map((year) => new Option(year, year)));
    const upcoming = overview.upcoming.slice(0, 5).map((row) => {
      const line = element("li");
      const when = row.scheduled_at ? ` · ${row.scheduled_at.slice(11, 16)} ET` : "";
      line.append(`${row.day}${when} · `, sourceLink(row.source_url, row.title));
      return line;
    });
    $("upcoming-releases").replaceChildren(...(upcoming.length ? upcoming : [element("li", "No upcoming dates in the local calendar.")]));
    $("refresh-sources").replaceChildren(...Object.entries(sourceNames).map(([key, label]) => {
      const source = overview.sources[key];
      const date = overview.latest[key];
      const recent = date ? ` · ${key === "cpi-schedule" ? "Scheduled through" : "Latest"} ${date}` : "";
      const success = source?.succeeded_at ? ` · Checked ${new Date(source.succeeded_at).toISOString().slice(0, 16).replace("T", " ")} UTC` : "";
      return element("li", `${label}${recent}${success} · ${source?.error || (source ? "OK" : "No live refresh recorded")}`);
    }));
    if (Object.values(overview.sources).some((source) => source.error)) $("market-refresh").open = true;
  } catch {
    $("upcoming-releases").replaceChildren(element("li", "Calendar unavailable."));
    $("refresh-sources").replaceChildren(element("li", "Source status unavailable."));
  }
  for (const field of form.querySelectorAll("select")) {
    if ([...field.options].some((option) => option.value === initial.get(field.name))) field.value = initial.get(field.name);
  }
  if (!initial.has("family")) form.elements.family.value = defaults[form.elements.view.value];
  refresh();
}
form.addEventListener("submit", (event) => event.preventDefault());
form.addEventListener("change", (event) => {
  if (event.target.name === "view") form.elements.family.value = defaults[event.target.value];
  refresh();
});
series.addEventListener("change", () => plot().catch(() => { $("study-chart-panel").hidden = true; }));
eventSelect.addEventListener("change", inspect);
$("study-open-evidence").addEventListener("click", openEvidence);
sheet.addEventListener("close", () => $("study-evidence-slot").append($("study-evidence")));
mobile.addEventListener("change", () => { if (!mobile.matches && sheet.open) sheet.close(); });
start();
