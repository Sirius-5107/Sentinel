"use strict";

const element = (id) => document.getElementById(id);
const region = element("region");
const sector = element("sector");
const charts = ["regional-chart", "sector-chart", "timeline-chart"].map(element);
const sentiments = ["bearish", "neutral", "mixed", "bullish"];
const severities = {low: "#819b90", medium: "#377d68", high: "#c58339", critical: "#a44f44"};
const chartConfig = {displayModeBar: false, responsive: true};
const axis = {automargin: true, gridcolor: "#e4ebe3", zeroline: false};
const layout = {
  paper_bgcolor: "transparent",
  plot_bgcolor: "transparent",
  font: {family: "Inter, system-ui, sans-serif", color: "#3b4e43", size: 11},
  margin: {l: 28, r: 12, b: 34, t: 16},
};

let events = [];
let visible = [];
let selection = null;

function label(value) {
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

function renderEvidence(scrollToEvidence = false) {
  const rows = selection ? visible.filter(selection.matches) : visible;
  element("evidence-count").textContent = selection
    ? `${selection.label} · ${formatCount(rows.length, "event")}`
    : formatCount(rows.length, "event");
  element("clear-selection").hidden = !selection;
  const list = element("event-list");
  list.replaceChildren();
  if (!rows.length) {
    const message = document.createElement("p");
    message.textContent = "No events match this selection.";
    list.append(message);
  }
  for (const row of rows) {
    const details = document.createElement("details");
    const heading = document.createElement("summary");
    heading.textContent = row.title;
    const metadata = document.createElement("span");
    metadata.className = "event-meta";
    metadata.textContent = `${row.day} UTC · ${label(row.region)} · ${label(row.severity)} severity`;
    heading.append(metadata);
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
      item.append(link);
      articles.append(item);
    }
    details.append(heading, summary);
    if (articles.childElementCount) {
      details.append(articles);
    } else {
      const missing = document.createElement("p");
      missing.textContent = "No source articles recorded.";
      details.append(missing);
    }
    list.append(details);
  }
  if (rows.length) list.firstElementChild.open = true;
  list.scrollTop = 0;
  if (scrollToEvidence && !visibleInViewport(element("evidence-title"))) {
    element("evidence").scrollIntoView({block: "nearest"});
  }
}

function visibleInViewport(node) {
  const {top, bottom} = node.getBoundingClientRect();
  return top >= 0 && bottom <= window.innerHeight;
}

function drillDown(description, matches) {
  selection = {label: description, matches};
  renderEvidence(true);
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
  await Plotly.newPlot(chart, traces, {...layout, ...overrides}, chartConfig);
  chart.on("plotly_click", ({points}) => onPoint(points[0]));
}

function drawRegions() {
  const counts = countBy(visible, "region");
  const keys = [...counts.keys()].sort((a, b) => counts.get(a) - counts.get(b));
  return draw(charts[0], [{
    type: "bar", orientation: "h", x: keys.map((key) => counts.get(key)),
    y: keys.map(label), customdata: keys, marker: {color: "#378368"},
    hovertemplate: "%{y} · %{x} events<extra></extra>",
  }], {xaxis: {...axis, dtick: 1}, yaxis: {...axis, showgrid: false}},
  (point) => drillDown(label(point.customdata), (row) => row.region === point.customdata));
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
    drillDown(`${label(key)} · ${label(sentiment)}`,
      (row) => row.sector === key && row.sentiment === sentiment);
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
  }, ({customdata: day, data: {meta: severity}}) =>
    drillDown(`${day} UTC · ${label(severity)}`, (row) =>
      row.day === day && row.severity === severity));
}

async function render() {
  selection = null;
  visible = events.filter((row) =>
    (!region.value || row.region === region.value) && (!sector.value || row.sector === sector.value));
  element("event-count").textContent = visible.length;
  element("severity-count").textContent = visible.filter(
    (row) => ["high", "critical"].includes(row.severity)).length;
  element("sector-count").textContent = new Set(visible.map((row) => row.sector)
    .filter((value) => !["unknown", "unclassified"].includes(value))).size;
  element("source-count").textContent = new Set(visible.flatMap(
    (row) => row.articles.map((article) => article.id))).size;
  renderEvidence();
  await Promise.all([drawRegions(), drawSectors(), drawTimeline()]);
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
    const response = await fetch("./dashboard/events", {cache: "no-store"});
    if (!response.ok) throw new Error("Could not load stored market events.");
    events = (await response.json()).map(({event, articles}) => ({
      ...event, sector: event.sector ?? "unclassified",
      day: new Date(event.occurred_at).toISOString().slice(0, 10), articles,
    }));
    updateOptions(region, [...countBy(events, "region").keys()].sort());
    updateOptions(sector, [...countBy(events, "sector").keys()].sort());
    element("coverage").textContent = events.length
      ? `Latest ${formatCount(events.length, "event")} · ${events.at(-1).day} to ${events[0].day} UTC`
      : "No market events are stored yet.";
    element("workspace").hidden = false;
    await render();
  } catch {
    element("coverage").textContent = "Market data unavailable.";
    showError("Could not load the dashboard. Refresh to try again.");
  } finally {
    button.disabled = false;
  }
}

for (const filter of [region, sector]) {
  filter.addEventListener("change", () => render().catch(() => showError("Could not update charts.")));
}
element("refresh").addEventListener("click", refresh);
element("clear-selection").addEventListener("click", () => {
  selection = null;
  renderEvidence();
});
refresh();
