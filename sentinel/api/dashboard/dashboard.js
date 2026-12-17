"use strict";

const element = (id) => document.getElementById(id);
const region = element("region");
const sector = element("sector");
const day = element("market-day");
const severityFilter = element("market-severity");
const sentimentFilter = element("market-sentiment");
const filters = [region, sector, day, severityFilter, sentimentFilter];
const narrow = matchMedia("(max-width: 760px)");
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const charts = ["regional-chart", "sector-chart", "timeline-chart"].map(element);
const sentiments = ["bearish", "neutral", "mixed", "bullish"];
const severities = {low: "#819b90", medium: "#377d68", high: "#c58339", critical: "#a44f44"};
const chartConfig = {displayModeBar: false, responsive: true};
const axis = {automargin: true, gridcolor: "#e4ebe3", zeroline: false};
const layout = {
  paper_bgcolor: "transparent",
  plot_bgcolor: "transparent",
  font: {family: "Instrument Sans, system-ui, sans-serif", color: "#3b4e43", size: 12},
  margin: {l: 28, r: 12, b: 34, t: 16},
};

let events = [];
let visible = [];
let selectedId = history.state?.event ?? null;
let loaded = false;
let animation;

function label(value) {
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  if (value === "us") return "US";
  if (value === "asia_pacific") return "Asia Pacific";
  return value.replaceAll("_", " ").replace(/\b\w/g, (char) => char.toUpperCase());
}

function countBy(rows, field) {
  const counts = new Map();
  for (const row of rows) counts.set(row[field], (counts.get(row[field]) ?? 0) + 1);
  return counts;
}

function updateOptions(select, values) {
  const current = select.value;
  while (select.options.length > 1) select.remove(1);
  for (const value of values) select.add(new Option(label(value), value));
  select.value = values.includes(current) ? current : "";
}

function formatCount(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function choose(row, openDetail = false) {
  selectedId = row.id;
  if (openDetail && narrow.matches) {
    history.pushState({event: row.id}, "", "#event=" + row.id);
  }
  showEvidence(openDetail);
}

function showEvidence(focus = false) {
  const row = visible.find((event) => event.id === selectedId);
  const detail = element("evidence");
  const content = element("selected-evidence");
  const mobile = narrow.matches && Boolean(history.state?.event) && Boolean(row);
  element("workspace").classList.toggle("detail-open", mobile);
  for (const node of document.querySelectorAll(".masthead, .page-header, .toolbar, .filter-status, .event-stream, .market-context")) {
    node.inert = mobile;
  }
  detail.hidden = !row;
  for (const button of document.querySelectorAll(".event-row")) {
    button.setAttribute("aria-pressed", String(button.dataset.id === selectedId));
  }
  content.replaceChildren();
  if (!row) return;
  const heading = document.createElement("h3");
  heading.textContent = row.title;
  const summary = document.createElement("p");
  summary.className = "event-summary";
  summary.textContent = row.summary;
  const articles = document.createElement("ul");
  articles.className = "sources";
  for (const source of row.articles) {
    const url = new URL(source.url);
    if (!["http:", "https:"].includes(url.protocol)) continue;
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = url.href;
    link.textContent = source.title;
    const publisher = document.createElement("span");
    publisher.className = "event-meta";
    publisher.textContent = url.hostname.replace(/^www\./, "");
    item.append(link, publisher);
    articles.append(item);
  }
  content.append(heading, summary, articles);
  if (!articles.childElementCount) {
    const missing = document.createElement("p");
    missing.textContent = "No source articles recorded.";
    content.append(missing);
  }
  animation?.cancel();
  if (!reduced.matches) {
    animation = content.animate(
      [{opacity: 0, transform: mobile ? "translateX(12px)" : "translateY(4px)"},
       {opacity: 1, transform: "none"}],
      {duration: 170, easing: "ease-out"},
    );
  }
  if (mobile && focus) element("evidence-title").focus();
}

function renderTimeline() {
  element("evidence-count").textContent = formatCount(visible.length, "event");
  element("clear-selection").hidden = !filters.some((filter) => filter.value);
  const list = element("event-list");
  const focused = document.activeElement?.dataset?.id;
  list.replaceChildren();
  if (!visible.length) {
    const message = document.createElement("p");
    message.textContent = events.length ? "No events match these filters." : "No stored events yet.";
    list.append(message);
  }
  let groupDay;
  for (const row of visible) {
    if (row.day !== groupDay) {
      groupDay = row.day;
      const heading = document.createElement("h3");
      heading.className = "timeline-date";
      heading.textContent = row.day + " UTC";
      list.append(heading);
    }
    const button = document.createElement("button");
    button.className = "event-row";
    button.dataset.id = row.id;
    button.type = "button";
    button.textContent = row.title;
    const metadata = document.createElement("span");
    metadata.className = "event-meta";
    metadata.textContent = [label(row.region), label(row.sector), formatCount(row.articles.length, "source")].join(" · ");
    button.append(metadata);
    button.addEventListener("click", () => choose(row, true));
    list.append(button);
    if (focused === row.id) button.focus({preventScroll: true});
  }
  showEvidence();
}

function drillDown(...values) {
  for (const [control, value] of values) control.value = value;
  updateView();
}

async function draw(chart, traces, overrides, onPoint) {
  if (!visible.length) {
    Plotly.purge(chart);
    const message = document.createElement("p");
    message.className = "empty";
    message.textContent = "No events to chart.";
    chart.replaceChildren(message);
    return;
  }
  await Plotly.react(chart, traces, {...layout, ...overrides}, chartConfig);
  chart.removeAllListeners("plotly_click");
  chart.on("plotly_click", ({points}) => { if (points.length) onPoint(points[0]); });
}

function drawRegions() {
  const counts = countBy(visible, "region");
  const keys = [...counts.keys()].sort((a, b) => counts.get(a) - counts.get(b));
  return draw(charts[0], [{
    type: "bar", orientation: "h", x: keys.map((key) => counts.get(key)),
    y: keys.map(label), customdata: keys, marker: {color: "#378368"},
    hovertemplate: "%{y} · %{x} events<extra></extra>",
  }], {xaxis: {...axis, dtick: 1}, yaxis: {...axis, showgrid: false}},
  (point) => drillDown([region, point.customdata]));
}

function drawSectors() {
  const sectors = [...countBy(visible, "sector").keys()].sort().reverse();
  const values = sectors.map((key) => {
    const counts = countBy(visible.filter((row) => row.sector === key), "sentiment");
    return sentiments.map((value) => counts.get(value) ?? 0);
  });
  return draw(charts[1], [{
    type: "heatmap", x: sentiments.map(label), y: sectors.map(label), z: values,
    texttemplate: "%{z}", xgap: 4, ygap: 4, zmin: 0, zmax: Math.max(1, ...values.flat()),
    colorscale: [[0, "#f0f4ef"], [1, "#8abca6"]], showscale: false,
    hovertemplate: "%{y} · %{x} · %{z} events<extra></extra>",
  }], {xaxis: {...axis, type: "category", showgrid: false}, yaxis: {...axis, showgrid: false}},
  ({pointNumber: [rowIndex, columnIndex]}) => {
    const key = sectors[rowIndex];
    const sentiment = sentiments[columnIndex];
    drillDown([sector, key], [sentimentFilter, sentiment]);
  });
}

function drawTimeline() {
  const traces = Object.entries(severities).flatMap(([key, color]) => {
    const counts = countBy(visible.filter((row) => row.severity === key), "day");
    const days = [...counts.keys()].sort();
    if (!days.length) return [];
    return [{
      type: "bar", name: label(key), x: days, y: days.map((day) => counts.get(day)),
      customdata: days, meta: key, marker: {color},
      hovertemplate: "%{x|%b %d, %Y} UTC · %{y} events<extra>%{fullData.name}</extra>",
    }];
  });
  return draw(charts[2], traces, {
    barmode: "stack", legend: {orientation: "h", y: -0.19},
    xaxis: {...axis, type: "date", showgrid: false},
    yaxis: {...axis, rangemode: "tozero", dtick: 1},
    margin: {...layout.margin, b: 48},
  }, ({customdata: pickedDay, data: {meta: severity}}) =>
    drillDown([day, pickedDay], [severityFilter, severity]));
}

async function render() {
  visible = events.filter((row) =>
    (!region.value || row.region === region.value) && (!sector.value || row.sector === sector.value) &&
    (!day.value || row.day === day.value) && (!severityFilter.value || row.severity === severityFilter.value) &&
    (!sentimentFilter.value || row.sentiment === sentimentFilter.value));
  if (!visible.some((event) => event.id === selectedId)) {
    const disappeared = selectedId && !events.some((event) => event.id === selectedId);
    selectedId = (visible.find((event) => event.articles.length) ?? visible[0])?.id;
    if (disappeared) {
      showError(selectedId ? "That event is outside the latest results. Showing another event." :
        "That event is outside the latest results.");
    }
  }
  element("event-count").textContent = visible.length;
  element("severity-count").textContent = visible.filter(
    (row) => ["high", "critical"].includes(row.severity)).length;
  element("sector-count").textContent = new Set(visible.map((row) => row.sector)
    .filter((value) => !["unknown", "unclassified"].includes(value))).size;
  element("source-count").textContent = new Set(visible.flatMap(
    (row) => row.articles.map((article) => article.id))).size;
  renderTimeline();
  if (document.querySelector(".market-context").open) {
    await Promise.all([drawRegions(), drawSectors(), drawTimeline()]);
  }
}

function showError(message) {
  const error = element("error");
  error.textContent = message;
  error.hidden = false;
}

async function refresh() {
  const button = element("refresh");
  button.disabled = true;
  element("error").hidden = true;
  try {
    const response = await fetch("./events", {cache: "no-store"});
    if (!response.ok) throw new Error("Could not load stored market events.");
    events = (await response.json()).map(({event, articles}) => ({
      ...event, sector: event.sector ?? "unclassified",
      day: new Date(event.occurred_at).toISOString().slice(0, 10), articles,
    }));
    updateOptions(region, [...countBy(events, "region").keys()].sort());
    updateOptions(sector, [...countBy(events, "sector").keys()].sort());
    updateOptions(day, [...countBy(events, "day").keys()].sort().reverse());
    updateOptions(severityFilter, [...countBy(events, "severity").keys()].sort());
    updateOptions(sentimentFilter, [...countBy(events, "sentiment").keys()].sort());
    loaded = true;
    const refreshed = new Date().toISOString().slice(11, 16);
    element("coverage").textContent = events.length
      ? `Latest ${formatCount(events.length, "event")} of up to 100 · ${events.at(-1).day} to ${events[0].day} UTC`
      : "No market events are stored yet.";
    element("coverage").textContent += " · Refreshed " + refreshed + " UTC";
    element("workspace").hidden = false;
    await render();
  } catch {
    if (!loaded) element("coverage").textContent = "Market data unavailable.";
    showError(loaded ? "Refresh failed. Showing the previous results." : "Could not load events. Try refreshing.");
  } finally {
    button.disabled = false;
  }
}

function updateView() {
  render().catch(() => showError("Could not update the market view."));
}
for (const filter of filters) filter.addEventListener("change", updateView);
document.querySelector(".market-context").addEventListener("toggle", updateView);
element("refresh").addEventListener("click", refresh);
element("clear-selection").addEventListener("click", () => {
  for (const filter of filters) filter.value = "";
  updateView();
});
element("back-to-events").addEventListener("click", () => history.back());
window.addEventListener("popstate", () => {
  if (history.state?.event) selectedId = history.state.event;
  showEvidence();
  if (!history.state?.event) {
    document.querySelector(`[data-id="${selectedId}"]`)?.focus({preventScroll: true});
  }
});
narrow.addEventListener("change", () => showEvidence());
refresh();
