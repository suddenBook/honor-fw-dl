/** Lists narrow down to one build. Each offers what is left inside the pick before it. */

const LISTS = [
  { id: "series", items: (all) => all.series, key: (series) => series.name },
  { id: "model", items: (series) => series.models, key: (model) => model.name },
  { id: "region", items: (model) => model.regions, key: (region) => region.code, name: (region) => region.name },
  { id: "number", items: numbersIn, key: (number) => number.model, name: (number) => number.label, optional: true },
  { id: "variant", items: (number) => number.builds, key: (build) => build.variant, optional: true },
];
const levelOf = (input) => LISTS.findIndex((list) => list.id === input.name);
const CDN = "https://update.hihonorcdn.com/TDS/data/bl/files/";
const ROLES = ["Base", "Cust", "Preload"];
/** The same width at which the stylesheet stacks the lists. */
const stacked = matchMedia("(width < 76rem)");
const $ = (id) => document.getElementById(id);
const collator = new Intl.Collator("en", { numeric: true });
const slug = (name) => name.toLowerCase().replace(/[^a-z0-9+]+/g, "-").replace(/-$/, "");
const byKeyboard = (target) => target.matches(":focus-visible");

let catalog = { series: [], files: {} };
/** One step per list on the way: its entries, and the picked one as long as there is one. */
let steps = [];

/** The model numbers sold in a region, each with its builds. */
function numbersIn({ builds }) {
  const inOrder = builds.toSorted((a, b) =>
    collator.compare(a.label, b.label) || collator.compare(a.model, b.model) || collator.compare(a.variant, b.variant));
  return [...Map.groupBy(inOrder, (build) => build.model)]
    .map(([model, group]) => ({ model, label: group[0].label, builds: group }));
}

/** Follow an address path as far as it is valid. A list with a single entry needs no pick. */
function follow(path) {
  const found = [];
  let inside = catalog;
  for (const [level, { items: inIt, key }] of LISTS.entries()) {
    const items = inIt(inside);
    const picked = items.length === 1 ? items[0] : items.find((item) => slug(key(item)) === path[level]);
    found.push({ items, picked });
    if (!picked) break;
    inside = picked;
  }
  return found;
}

const picks = () => steps.map((step) => step.picked).filter(Boolean);
const path = () => picks().map((pick, level) => slug(LISTS[level].key(pick)));

function element(tag, text, properties = {}) {
  return Object.assign(document.createElement(tag), { textContent: text }, properties);
}

/** Different phones may print the same model number. Then the firmware's own number is shown too. */
const twins = (names) => new Set(names).size < names.length;

/** An optional list shows up only where there is a choice. */
function fillList({ id, key, name = key, optional }, { items = [], picked } = {}) {
  const list = $(id);
  const names = items.map(name);
  const signature = items.map(key).join();
  if (list.dataset.items !== signature) {
    list.dataset.items = signature;
    list.querySelectorAll("label").forEach((label) => label.remove());
    list.querySelector("div").prepend(...items.map((item, index) => {
      const label = element("label", "");
      label.append(
        element("input", "", { type: "radio", name: id, value: slug(key(item)) }),
        element("span", names[index]),
      );
      if (id === "region" || twins(names)) label.append(element("small", key(item)));
      return label;
    }));
  }
  list.hidden = items.length < (optional ? 2 : 1);
  list.removeAttribute("data-open");
  for (const [index, input] of list.querySelectorAll("input").entries()) input.checked = items[index] === picked;
}

function size(bytes) {
  const [unit, divisor] = bytes >= 1e9 ? ["gigabyte", 1e9] : bytes >= 1e6 ? ["megabyte", 1e6] : ["kilobyte", 1e3];
  const digits = unit === "gigabyte" ? 1 : 0;
  return new Intl.NumberFormat("en", { style: "unit", unit, maximumFractionDigits: digits })
    .format(bytes / divisor);
}

function month(date) {
  return new Intl.DateTimeFormat("en", { month: "long", year: "numeric", timeZone: "UTC" })
    .format(new Date(date));
}

function filesOf(build) {
  return build.files.map((id) => {
    const [name, bytes, sha256] = catalog.files[id];
    return { url: `${CDN}v${id}/f1/full/${name}`, name, bytes, sha256 };
  });
}

function fillResult(model, build) {
  $("result").hidden = !build;
  if (!build) return;
  const [number, servicePack] = build.version.replace(")", "").split("(");
  $("name").textContent = `HONOR ${model.name}`;
  $("version").textContent = number;
  if (servicePack) $("version").append(" ", element("small", servicePack));
  $("label").textContent = build.label;
  $("build").textContent = build.build;
  $("android").textContent = build.android;
  $("patch").textContent = month(build.patch);

  const files = filesOf(build);
  $("files").replaceChildren(...ROLES.map((role, index) => {
    const row = element("li", "");
    const file = files[index];
    // A phone whose preload has not changed since the factory has no file for it
    row.append(file ? element("a", role, { href: file.url }) : element("span", role));
    row.append(element("span", file ? size(file.bytes) : "not released", { className: "size" }));
    return row;
  }));
}

function render() {
  const [, model, region, , build] = picks();
  LISTS.forEach((list, level) => fillList(list, steps[level]));
  $("twins").hidden = !twins((steps[3]?.items ?? []).map((number) => number.label));
  $("example").textContent = steps[4]?.items[0].build ?? "";
  fillResult(model, build);
  document.title = [model && `HONOR ${model.name}`, region?.name].filter(Boolean).join(", ") || "HONOR firmware";
  $("status").textContent = build ? `${document.title}: ${build.version}` : "";
}

/** The series names travel between the opening view and their column. */
async function move() {
  const names = [...$("series").querySelectorAll("span")];
  names.forEach((name, index) => { name.style.viewTransitionName = `series-${index}`; });
  const transition = document.startViewTransition(render);
  transition.finished.finally(() => names.forEach((name) => { name.style.viewTransitionName = ""; }));
  await transition.ready.catch(() => {});
}

/** Every pick is a step in the browser history, except while the arrow keys walk through a list. */
async function go(target, walking = false) {
  const opening = !picks().length;
  steps = follow(target);
  if (opening !== !picks().length && document.startViewTransition) await move();
  else render();
  // The address comes last, since changing it can interrupt the movement
  const address = path().join("/");
  if (address === location.hash.slice(1)) return;
  history[walking ? "replaceState" : "pushState"](null, "", address ? `#${address}` : location.pathname);
}

function readAddress() {
  steps = follow(location.hash.slice(1).toLowerCase().split("/"));
  render();
  if (!stacked.matches) $("model").querySelector(":checked")?.scrollIntoView({ block: "nearest" });
}

async function copy(button, lines) {
  const label = (button.dataset.label ??= button.textContent);
  button.style.minInlineSize = `${button.offsetWidth}px`;
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    button.textContent = "Copied";
  } catch {
    button.textContent = "Not copied";
  }
  $("status").textContent = button.textContent;
  setTimeout(() => { button.textContent = label; }, 2000);
}

const main = document.querySelector("main");

main.addEventListener("change", ({ target }) => {
  const level = levelOf(target);
  const before = path();
  // The region stays picked when the next model is sold there too
  const region = level === 1 ? before.slice(2, 3) : [];
  go([...before.slice(0, level), target.value, ...region], byKeyboard(target) && level in before);
  if (byKeyboard(target)) return;
  $(target.name).removeAttribute("data-keyboard");
  // The list folds, which pulls the page up; continue from the picks
  if (stacked.matches) scrollTo(0, 0);
});

/** Tapping the pick of a folded list opens it for another one, and tapping it again folds it. */
main.addEventListener("click", ({ target }) => {
  if (!stacked.matches || target.type !== "radio" || byKeyboard(target)) return;
  if (target.value === path()[levelOf(target)]) $(target.name).toggleAttribute("data-open");
});

/** A list stays unfolded while the keyboard is in it. That can move the focused entry out of view. */
document.addEventListener("focusin", ({ target }) => {
  const keyboard = byKeyboard(target);
  for (const { id } of LISTS) {
    const list = $(id);
    if (!list.contains(target)) list.removeAttribute("data-keyboard");
    else if (keyboard) list.setAttribute("data-keyboard", "");
  }
  if (keyboard) target.scrollIntoView({ block: "nearest" });
});

$("home").addEventListener("click", (event) => {
  if (event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  go([]);
});

$("copy-links").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, filesOf(picks()[4]).map((file) => file.url));
});

$("copy-hashes").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, filesOf(picks()[4]).map((file) => `${file.sha256}  ${file.name}`));
});

const reply = await fetch("data/catalog.json").catch(() => undefined);
if (reply?.ok) {
  catalog = await reply.json();
  $("notice").hidden = true;
  readAddress();
  addEventListener("popstate", readAddress);
} else {
  $("notice").textContent = "The list did not load. Check your connection and reload the page.";
}
