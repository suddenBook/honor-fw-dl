/** Lists narrow down to one build. Each offers what is left inside the pick before it. */

const LISTS = [
  { id: "series", items: (all) => all },
  { id: "model", items: (series) => series.phones },
  { id: "region", items: (phone) => phone.regions },
  { id: "number", items: numbersIn, optional: true },
  { id: "version", items: versionsIn },
  { id: "variant", items: preloadsIn, optional: true },
];
const listOf = (input) => input.closest("fieldset");
const levelOf = (input) => LISTS.findIndex((list) => list.id === listOf(input).id);
const CDN = "https://update.hihonorcdn.com/TDS/data/bl/files/";
const ROLES = ["Base", "Cust", "Preload"];
/** The same width at which the stylesheet stacks the lists. */
const stacked = matchMedia("(width < 76rem)");
const $ = (id) => document.getElementById(id);
const main = document.querySelector("main");
const collator = new Intl.Collator("en", { numeric: true });
/** How an address calls an entry: by its code, or by its name if that is all it has. */
const slug = ({ code, name }) => (code ?? name).toLowerCase().replace(/[^a-z0-9+]+/g, "-").replace(/-$/, "");
const byKeyboard = (target) => target.matches(":focus-visible");

/** All series with their phones. The regions of a phone are there once its own file is loaded. */
let catalog = [];
/** One step per list on the way: its entries, and the picked one as long as there is one. */
let steps = [];
/** The path that was asked for last. It leads further than the steps while a phone is loading or did not load. */
let wanted = [];

/** Read a published file. Nothing comes back if it does not arrive within half a minute. */
async function read(name) {
  try {
    const reply = await fetch(`data/${name}.json`, { signal: AbortSignal.timeout(30_000) });
    return reply.ok ? await reply.json() : undefined;
  } catch {
    return undefined;
  }
}

/** Load the regions and files of a phone, unless they are on their way already. */
function load(phone) {
  return (phone.request ??= read(`phones/${phone.file}`).then((data) => {
    phone.request = undefined;
    phone.files = data?.files;
    phone.regions = data?.series[0].models[0].regions.map((region) => ({ ...region, small: region.code }));
  }));
}

/** Whether two entries have the same name. */
const twins = (names) => new Set(names).size < names.length;

/** The model numbers sold in a region, each with its builds. */
function numbersIn({ builds }) {
  const numbers = [...Map.groupBy(builds, (build) => build.model)]
    .map(([code, group]) => ({ code, name: group[0].label, builds: group }))
    .sort((a, b) => collator.compare(a.name, b.name) || collator.compare(a.code, b.code));
  if (!twins(numbers.map((number) => number.name))) return numbers;
  // Different phones may print the same model number. Then the firmware's own number is shown too.
  return numbers.map((number) => ({ ...number, small: number.code }));
}

/** The versions of a model number, newest first, each with its builds. */
function versionsIn({ builds }) {
  return [...Map.groupBy(builds, (build) => build.version)]
    .map(([name, group]) => ({ name, small: inWords(group[0].date, { month: "short" }), builds: group }));
}

/** The builds of a version. Their preload tells them apart, or else the whole build code. */
function preloadsIn({ builds }) {
  const whole = twins(builds.map((build) => build.variant));
  return builds
    .map((build) => ({ ...build, code: build.build, name: whole ? build.build : build.variant }))
    .sort((a, b) => collator.compare(a.variant, b.variant));
}

/** Follow a path as far as it is valid and loaded. A list with a single entry needs no pick. */
function follow(path) {
  const found = [];
  let inside = catalog;
  let ahead = path;
  for (const { items: inIt } of LISTS) {
    const items = inIt(inside);
    if (!items) break;
    let picked = items.find((item) => slug(item) === ahead[0]);
    // Behind a part that no longer exists, the path was meant for something else
    ahead = picked ? ahead.slice(1) : [];
    if (items.length === 1) [picked] = items;
    found.push({ items, picked });
    if (!picked) break;
    inside = picked;
  }
  return found;
}

const picks = () => steps.map((step) => step.picked).filter(Boolean);
const path = () => picks().map(slug);
/** Whether a phone is picked whose regions are not there yet. */
const loading = () => picks().slice(1, 2).some((phone) => !phone.regions);

function element(tag, text, properties = {}) {
  return Object.assign(document.createElement(tag), { textContent: text }, properties);
}

/** An optional list shows up only where there is a choice. */
function fillList({ id, optional }, { items = [], picked } = {}) {
  const list = $(id);
  // One code can have another name on another phone, and one version another date
  const signature = items.map((item) => [slug(item), item.name, item.small]).join();
  if (list.dataset.items !== signature) {
    list.dataset.items = signature;
    list.querySelectorAll("label").forEach((label) => label.remove());
    const inside = list.querySelector("div");
    inside.prepend(...items.map((item) => {
      const label = element("label", "");
      const name = element("span", "");
      // Where space is short, a version breaks before its service pack and a build code in the middle
      const [start, ...rest] = item.name.split(/(?=\(|R\d+P)/);
      name.append(start, ...rest.flatMap((part) => [element("wbr", ""), part]));
      label.append(element("input", "", { type: "radio", name: id, value: slug(item) }), name);
      if (item.small) label.append(element("small", item.small));
      return label;
    }));
    inside.scrollTop = 0;
  }
  list.hidden = items.length < (optional ? 2 : 1);
  list.removeAttribute("data-open");
  for (const input of list.querySelectorAll("input")) input.checked = picked && input.value === slug(picked);
}

function size(bytes) {
  const [unit, divisor] = bytes >= 1e9 ? ["gigabyte", 1e9] : bytes >= 1e6 ? ["megabyte", 1e6] : ["kilobyte", 1e3];
  const digits = unit === "gigabyte" ? 1 : 0;
  return new Intl.NumberFormat("en", { style: "unit", unit, maximumFractionDigits: digits })
    .format(bytes / divisor);
}

/** A date with its year and the parts that are asked for. */
function inWords(date, parts) {
  return new Intl.DateTimeFormat("en", { ...parts, year: "numeric", timeZone: "UTC" })
    .format(new Date(date));
}

/** The files of the build that is shown. */
function files() {
  const [, phone, , , , build] = picks();
  return build.files.map((id) => {
    const [name, bytes, sha256] = phone.files[id];
    return { url: `${CDN}v${id}/f1/full/${name}`, name, bytes, sha256 };
  });
}

function fillResult(phone, build) {
  $("result").hidden = !build;
  if (!build) return;
  const [, number, rest] = build.version.match(/([\d.]+)(.*)/);
  $("name").textContent = `HONOR ${phone.name}`;
  $("headline").textContent = number;
  if (rest) $("headline").append(" ", element("small", rest.replace(/[()]+/g, " ").trim()));
  $("label").textContent = build.label;
  $("build").textContent = build.build;
  $("android").textContent = build.android;
  $("patch").textContent = inWords(build.patch, { month: "long" });
  $("uploaded").textContent = inWords(build.date, { month: "long", day: "numeric" });

  const zips = files();
  // Some old builds come in one file
  const roles = zips.length > 1 ? ROLES : ["Full package"];
  $("files").replaceChildren(...roles.map((role, index) => {
    const row = element("li", "");
    const zip = zips[index];
    // A phone whose preload has not changed since the factory has no file for it
    row.append(zip ? element("a", role, { href: zip.url }) : element("span", role));
    row.append(element("span", zip ? size(zip.bytes) : "not released", { className: "size" }));
    return row;
  }));
}

/** A line in the place of what is missing. */
function tell(text) {
  const notice = $("notice");
  notice.toggleAttribute("data-loading", loading());
  notice.textContent = text;
  notice.hidden = !text;
}

/** Draw the lists from a level on, and what follows from their picks. */
function render(from = 0) {
  const [, phone, region, , , build] = picks();
  for (const [level, list] of LISTS.entries()) if (level >= from) fillList(list, steps[level]);
  $("twins").hidden = !steps[3]?.items[0].small;
  const [preload] = steps[5]?.items ?? [];
  $("example").textContent = preload?.build ?? "";
  $("hint").hidden = preload?.name === preload?.build;
  fillResult(phone, build);
  tell(loading() ? "Loading" : "");
  // The columns before a phone that is loading stay where they are
  if (!loading()) main.toggleAttribute("data-crowded", !$("number").hidden && !$("version").hidden);
  document.title = [phone && `HONOR ${phone.name}`, region?.name, build?.version].filter(Boolean).join(", ") || "HONOR firmware";
  $("status").textContent = build ? document.title : "";
}

/** Long lists scroll. Bring the picks from a level on into view. */
function reveal(from) {
  if (stacked.matches) return;
  for (const { id } of LISTS.slice(from)) {
    $(id).querySelector(":checked")?.scrollIntoView({ block: "nearest" });
  }
}

/** The series names travel between the opening view and their column. */
async function move() {
  const names = [...$("series").querySelectorAll("span")];
  names.forEach((name, index) => { name.style.viewTransitionName = `series-${index}`; });
  const transition = document.startViewTransition(() => render());
  transition.finished.finally(() => names.forEach((name) => { name.style.viewTransitionName = ""; }));
  await transition.ready.catch(() => {});
}

/** Take a path as far as it leads. What is behind a phone that has to load stays wanted. */
function take(target) {
  steps = follow(target);
  wanted = loading() ? target : path();
  return wanted;
}

/** Every pick is a step in the browser history, except while the arrow keys walk through a list. */
async function go(target, walking = false) {
  const opening = !picks().length;
  const mine = take(target);
  // First the address, so that the browser remembers how far the lists were scrolled
  writeAddress(walking ? "replaceState" : "pushState");
  if (opening !== !picks().length && document.startViewTransition) await move();
  else render();
  // Something else may have been picked during the movement
  if (wanted !== mine) return;
  reveal(2);
  arrive(2);
}

function readAddress() {
  take(location.hash.slice(1).toLowerCase().split("/"));
  render();
  reveal(1);
  arrive(1);
  writeAddress("replaceState");
}

function writeAddress(change) {
  const address = wanted.join("/");
  if (address === location.hash.slice(1)) return;
  try {
    history[change](null, "", address ? `#${address}` : location.pathname);
  } catch {
    // Safari allows 100 changes in ten seconds, which a held arrow key can exceed
    setTimeout(writeAddress, 1000, "replaceState");
  }
}

/** Draw what is behind the picked phone once it is loaded, with the picks from a level on in view. */
async function arrive(from) {
  if (!loading()) return;
  const mine = wanted;
  const [, phone] = picks();
  await load(phone);
  // Only the last pick is drawn, whatever arrives after it
  if (wanted !== mine) return;
  if (phone.regions) {
    take(mine);
    // The lists before stay as they are, since one may be open for another pick
    render(2);
    reveal(from);
    writeAddress("replaceState");
  } else {
    // Without the pick, a second click on the phone tries again
    steps[1].picked = undefined;
    render(1);
    tell(`${phone.name} did not load. Check your connection and pick it again.`);
  }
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

main.addEventListener("change", ({ target }) => {
  const level = levelOf(target);
  // The region stays picked when the next phone is sold there too. One that did not load keeps the whole path.
  const chosen = steps[2]?.items.length === 1 ? 2 : 3;
  const kept = level === 1 ? wanted.slice(2, target.value === wanted[1] ? undefined : chosen) : [];
  const walking = byKeyboard(target) && level in wanted;
  go([...wanted.slice(0, level), target.value, ...kept], walking);
  if (byKeyboard(target)) return;
  for (const { id } of LISTS) $(id).removeAttribute("data-keyboard");
  // The list folds, which pulls the page up; continue from the picks
  if (stacked.matches || level === 0) scrollTo(0, 0);
});

/** Tapping the pick of a folded list opens it for another one, and tapping it again folds it. */
main.addEventListener("click", ({ target }) => {
  if (!stacked.matches || target.type !== "radio" || byKeyboard(target)) return;
  const level = levelOf(target);
  // A list with a single entry has nothing else to offer
  if (target.value !== path()[level] || steps[level].items.length === 1) return;
  if (listOf(target).toggleAttribute("data-open")) target.scrollIntoView({ block: "center" });
});

/** A list stays unfolded while the keyboard is in it. That can move the focused entry out of view. */
document.addEventListener("focusin", ({ target }) => {
  // Nothing folds under a pointer that is about to click
  if (!byKeyboard(target)) return;
  for (const { id } of LISTS) $(id).toggleAttribute("data-keyboard", $(id).contains(target));
  target.scrollIntoView({ block: "nearest" });
});

$("home").addEventListener("click", (event) => {
  // Without a list, the link loads the page again
  if (event.ctrlKey || event.metaKey || event.shiftKey || !catalog.length) return;
  event.preventDefault();
  go([]);
});

$("copy-links").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, files().map((file) => file.url));
});

$("copy-hashes").addEventListener("click", ({ currentTarget }) => {
  copy(currentTarget, files().map((file) => `${file.sha256}  ${file.name}`));
});

catalog = (await read("phones")) ?? [];
if (catalog.length) {
  readAddress();
  addEventListener("popstate", readAddress);
} else {
  tell("The list did not load. Check your connection and reload the page.");
}
