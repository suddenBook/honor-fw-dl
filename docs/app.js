/** Three lists narrow down to one build: series, then model, then region. */

const CDN = "https://update.hihonorcdn.com/TDS/data/bl/files/";
const LISTS = ["series", "model", "region"];
/** The same width at which the stylesheet stacks the lists. */
const stacked = matchMedia("(width < 68rem)");
const $ = (id) => document.getElementById(id);
const slug = (name) => name.toLowerCase().replace(/[^a-z0-9+]+/g, "-").replace(/-$/, "");
/** A list with a single entry needs no pick. */
const only = (list) => (list.length === 1 ? list[0] : undefined);
const byKeyboard = (target) => target.matches(":focus-visible");

let catalog = { series: [], files: {} };
/** What the page shows now: the picked series, model and region, and the matching build. */
let shown = {};

/** Follow an address path as far as it is valid: series/model/region, then firmware model/variant. */
function resolve([seriesSlug, modelSlug, regionSlug, number, variant]) {
  const series = catalog.series.find((s) => slug(s.name) === seriesSlug);
  const models = series?.models ?? [];
  const model = only(models) ?? models.find((m) => slug(m.name) === modelSlug);
  const regions = model?.regions ?? [];
  const region = only(regions) ?? regions.find((r) => slug(r.code) === regionSlug);
  const builds = region?.builds ?? [];
  const chosen = builds.filter((b) => slug(b.model) === number);
  const build = chosen.find((b) => slug(b.variant) === variant) ?? chosen[0] ?? builds[0];
  return { series, model, region, build };
}

function pathOf({ series, model, region, build }) {
  const path = [series?.name, model?.name, region?.code].filter(Boolean).map(slug);
  if (build && build !== region.builds[0]) path.push(slug(build.model), slug(build.variant));
  return path;
}

function element(tag, text, properties = {}) {
  return Object.assign(document.createElement(tag), { textContent: text }, properties);
}

function fillList(list, items, picked) {
  const signature = items.map((item) => item.value).join();
  if (list.dataset.items !== signature) {
    list.dataset.items = signature;
    list.querySelectorAll("label").forEach((label) => label.remove());
    list.querySelector("legend").after(...items.map(({ value, name, note }) => {
      const label = element("label", "");
      label.append(element("input", "", { type: "radio", name: list.id, value }), element("span", name));
      if (note) label.append(element("small", note));
      return label;
    }));
  }
  list.hidden = items.length === 0;
  for (const input of list.querySelectorAll("input")) input.checked = input.value === picked;
}

/** Plain text for one option, a small menu for several. */
function choice(name, label, options, picked, onPick) {
  if (options.length === 1) return element("span", options[0].text);
  const select = element("select", "", { name, ariaLabel: label });
  for (const { value, text } of options) {
    select.append(element("option", text, { value, selected: value === picked }));
  }
  select.addEventListener("change", () => {
    onPick(select.value);
    document.getElementsByName(name)[0].focus(); // the menu has been replaced by a new one
  });
  const menu = element("span", "", { className: "menu" });
  menu.append(select);
  return menu;
}

/** The numbers printed on the phones, with the firmware's own number where two print the same. */
function modelOptions(builds) {
  const models = new Map(builds.map((b) => [b.model, b.label]));
  const labels = [...models.values()];
  return [...models].map(([model, label]) => ({
    value: slug(model),
    text: labels.indexOf(label) === labels.lastIndexOf(label) ? label : `${label} (${model})`,
  }));
}

function variantOptions(builds) {
  const variants = builds.map((b) => ({ value: slug(b.variant), text: b.variant }));
  return variants.sort((a, b) => a.text.localeCompare(b.text, "en", { numeric: true }));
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

function fillResult() {
  const { model, region, build } = shown;
  $("result").hidden = !build;
  if (!build) return;
  const place = pathOf(shown).slice(0, 3);
  const siblings = region.builds.filter((b) => b.model === build.model);

  $("name").textContent = `HONOR ${model.name}`;
  const [number, servicePack] = build.version.replace(")", "").split("(");
  $("version").textContent = number;
  if (servicePack) $("version").append(" ", element("small", servicePack));
  $("number").replaceChildren(choice(
    "number", "Model", modelOptions(region.builds), slug(build.model),
    (picked) => go([...place, picked]),
  ));
  $("build").textContent = build.build;
  $("android").textContent = build.android;
  $("patch").textContent = month(build.patch);

  const files = filesOf(build);
  $("files").replaceChildren(...["Base", "Cust", "Preload"].map((role, index) => {
    const row = element("li", "");
    row.append(element("a", role, { href: files[index].url }));
    if (role === "Preload" && siblings.length > 1) {
      row.append(choice(
        "variant", "Preload variant", variantOptions(siblings), slug(build.variant),
        (picked) => go([...place, slug(build.model), picked]),
      ));
    }
    row.append(element("span", size(files[index].bytes), { className: "size" }));
    return row;
  }));
}

function render() {
  const { series, model, region, build } = shown;
  const picks = pathOf(shown);
  const named = (list = []) => list.map(({ name }) => ({ value: slug(name), name }));
  const places = (model?.regions ?? []).map((r) => ({ value: slug(r.code), name: r.name, note: r.code }));
  [named(catalog.series), named(series?.models), places]
    .forEach((items, level) => fillList($(LISTS[level]), items, picks[level]));
  fillResult();

  document.body.dataset.depth = [series, model, region].filter(Boolean).length;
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
async function go(path, walking = false) {
  const opening = !shown.series;
  shown = resolve(path);
  if (opening !== !shown.series && document.startViewTransition) await move();
  else render();
  // The address comes last, since changing it can interrupt the movement
  const address = pathOf(shown).join("/");
  if (address === location.hash.slice(1)) return;
  history[walking ? "replaceState" : "pushState"](null, "", address ? `#${address}` : location.pathname);
}

function readAddress() {
  shown = resolve(location.hash.slice(1).toLowerCase().split("/"));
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
  const level = LISTS.indexOf(target.name);
  if (level < 0) return;
  const picks = pathOf(shown);
  // The region stays picked when the next model is sold there too
  const region = level === 1 ? picks.slice(2, 3) : [];
  go([...picks.slice(0, level), target.value, ...region], byKeyboard(target) && level in picks);
  if (byKeyboard(target)) return;
  // The list folds, which pulls the page up; continue from the picks
  $(target.name).removeAttribute("data-open");
  if (stacked.matches) scrollTo(0, 0);
});

/** A folded list opens when its pick is tapped, or while the keyboard is in it. */
main.addEventListener("click", ({ target }) => {
  const picked = target.type === "radio" && target.value === pathOf(shown)[LISTS.indexOf(target.name)];
  if (picked && !byKeyboard(target)) $(target.name).toggleAttribute("data-open");
});

document.addEventListener("focusin", ({ target }) => {
  if (!byKeyboard(target)) return;
  for (const id of LISTS) $(id).toggleAttribute("data-open", $(id).contains(target));
  target.scrollIntoView({ block: "nearest" });
});

$("home").addEventListener("click", (event) => {
  if (event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  go([]);
});

$("copy-links").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, filesOf(shown.build).map((file) => file.url));
});

$("copy-hashes").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, filesOf(shown.build).map((file) => `${file.sha256}  ${file.name}`));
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
