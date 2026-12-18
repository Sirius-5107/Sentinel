"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("brief-form");
const route = "./dashboard/briefs";
const motion = matchMedia("(prefers-reduced-motion: reduce)");
const stages = {
  queued: "Brief queued", collecting: "Collecting source reports",
  processing: "Processing articles", analyzing: "Analyzing developments",
  preparing: "Preparing the brief",
};
let displayed;
let downloadUrl;
let observer;

function unescapeText(value) {
  return value.replace(/\\([\\`*_{}\[\]<>!|~])/g, "$1");
}

function addInline(node, value) {
  const tokens = /(?<!\\)\[((?:\\.|[^\[\]\\])+)\]\(((?:https?:\/\/|\.\/dashboard\/research\?)[^\s)]+)\)|(?<!\\)\*\*((?:\\.|[^*\\])+)\*\*/g;
  let end = 0;
  for (const match of value.matchAll(tokens)) {
    node.append(unescapeText(value.slice(end, match.index)));
    if (match[2]) {
      const anchor = document.createElement("a");
      anchor.href = match[2];
      anchor.textContent = unescapeText(match[1]);
      node.append(anchor);
    } else {
      const strong = document.createElement("strong");
      strong.textContent = unescapeText(match[3]);
      node.append(strong);
    }
    end = match.index + match[0].length;
  }
  node.append(unescapeText(value.slice(end)));
}

function focusSection(id) {
  const section = byId(id);
  if (!section) return;
  section.querySelector("h2").focus({preventScroll: true});
  section.scrollIntoView({behavior: motion.matches ? "instant" : "smooth"});
}

function render(job) {
  if (!job) return;
  const notion = byId("notion-edition");
  notion.hidden = !/^https?:\/\//i.test(job.publication_url ?? "");
  if (!notion.hidden) notion.href = job.publication_url;
  if (job.id === displayed) return;
  displayed = job.id;
  const body = byId("edition-body");
  const navigation = byId("section-links");
  const jump = byId("jump");
  observer?.disconnect();
  observer = new IntersectionObserver((entries) => {
    for (const entry of entries.filter((item) => item.isIntersecting)) {
      for (const link of navigation.querySelectorAll("a")) {
        if (link.hash === "#" + entry.target.id) link.setAttribute("aria-current", "location");
        else link.removeAttribute("aria-current");
      }
      jump.value = entry.target.id;
    }
  }, {rootMargin: "-6% 0px -76% 0px"});
  body.replaceChildren();
  navigation.replaceChildren();
  const watchlist = byId("watchlist-rail");
  watchlist.replaceChildren();
  watchlist.hidden = true;
  jump.replaceChildren(new Option("Choose a section", ""));
  let section = body;
  let list;
  const lines = job.markdown.split(/\r?\n/);
  const mode = lines.find((line) => /^\*\*(Model-assisted|Evidence-only) brief/.test(line));
  byId("edition-date").textContent = job.day + " UTC";
  byId("edition-meta").textContent = mode?.includes("Model-assisted") ? "Model-assisted brief" : "Evidence-only brief";
  for (const line of lines) {
    if (!line.startsWith("- ")) list = undefined;
    if (!line || /^# /.test(line) || line === mode) continue;
    if (/^## /.test(line)) {
      const title = line.slice(3);
      const id = title.toLowerCase().replace(/[^a-z0-9]+/g, "-");
      section = document.createElement("section");
      section.id = id;
      section.className = "brief-section";
      const heading = document.createElement("h2");
      heading.textContent = title;
      heading.tabIndex = -1;
      section.append(heading);
      body.append(section);
      const link = document.createElement("a");
      link.href = "#" + id;
      link.textContent = title;
      link.addEventListener("click", (event) => {
        event.preventDefault();
        focusSection(id);
      });
      navigation.append(link);
      jump.add(new Option(title, id));
      observer.observe(section);
    } else if (line.startsWith("- ")) {
      if (!list) {
        list = document.createElement("ul");
        section.append(list);
      }
      const item = document.createElement("li");
      addInline(item, line.slice(2));
      list.append(item);
      const theme = section.id === "watchlist" && item.querySelector("strong");
      if (theme) {
        if (watchlist.hidden) {
          const title = document.createElement("h2");
          title.textContent = "On the watchlist";
          watchlist.append(title);
          watchlist.hidden = false;
        }
        const themeLink = document.createElement("a");
        item.id = "watch-" + watchlist.childElementCount;
        themeLink.href = "#" + item.id;
        themeLink.textContent = theme.textContent.replace(/\.$/, "");
        watchlist.append(themeLink);
      }
    } else {
      const child = document.createElement(line.startsWith("### ") ? "h3" : "p");
      addInline(child, line.startsWith("### ") ? line.slice(4) : line);
      section.append(child);
    }
  }
  if (downloadUrl) URL.revokeObjectURL(downloadUrl);
  downloadUrl = URL.createObjectURL(new Blob([job.markdown], {type: "text/markdown;charset=utf-8"}));
  const download = byId("download");
  download.href = downloadUrl;
  download.download = "sentinel-" + job.day + ".md";
  download.hidden = false;
  byId("brief-empty").hidden = true;
  byId("reading-grid").hidden = false;
}

async function get(path, options) {
  const response = await fetch(path, {cache: "no-store", ...options});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "Could not reach Sentinel");
  }
  return response.json();
}

async function watch(job) {
  const status = byId("job-status");
  while (stages[job.status]) {
    const message = stages[job.status] + " · " + job.day + " UTC";
    if (status.textContent !== message) status.textContent = message;
    await new Promise((resolve) => setTimeout(resolve, 1500));
    job = await get(route + "/" + job.id);
  }
  if (job.status === "failed") throw new Error(job.error);
  render(job);
  status.textContent = "Draft ready";
}

async function action(run) {
  const button = byId("generate");
  button.disabled = true;
  byId("job-error").hidden = true;
  try {
    await run();
  } catch (error) {
    byId("job-status").textContent = displayed ? "Showing the last available brief" : "";
    byId("job-error").textContent = error.message || "Could not load the brief. Try again.";
    byId("job-error").hidden = false;
  } finally {
    button.disabled = false;
  }
}

byId("jump").addEventListener("change", (event) => focusSection(event.target.value));
form.addEventListener("submit", (event) => {
  event.preventDefault();
  action(async () => {
    await watch(await get(route, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Sentinel-Action": "generate"},
      body: JSON.stringify({day: byId("brief-day").value}),
    }));
  });
});

action(async () => {
  const state = await get(route);
  byId("brief-day").max = state.today;
  byId("brief-day").value = state.active?.day ?? state.draft?.day ?? state.today;
  render(state.draft);
  if (!state.draft) byId("brief-empty").hidden = false;
  if (state.active) await watch(state.active);
  else byId("job-status").textContent = state.draft ? "Draft ready" : "";
});
