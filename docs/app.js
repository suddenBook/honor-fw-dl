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
const query = $("query");
const collator = new Intl.Collator("en", { numeric: true });
/** How an address calls an entry: by its code, or by its name if that is all it has. A match comes with its own. */
const slug = ({ address, code, name }) => (
  address ?? (code ?? name).toLowerCase().replace(/[^a-z0-9+]+/g, "-").replace(/-$/, "")
);
const byKeyboard = (target) => target.matches(":focus-visible");

/** All series with their phones. The regions of a phone are there once its own file is loaded. */
let catalog = [];
/** One step per list on the way: its entries, and the picked one as long as there is one. */
let steps = [];
/** The path that was asked for last. It leads further than the steps while a phone is loading or did not load. */
let wanted = [];
/** The phone that did not load, until the next pick. */
let missing;
/** Where a search has ended, until the focus goes elsewhere. The list stays folded until an arrow key needs it. */
let landed;
/** The movement of the series names, until it starts. */
let movement;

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

/** What is being searched for. */
const sought = () => query.value.trim();
/** Whether nothing is picked and nothing is sought. */
const opening = () => !picks().length && !sought();
/** How the search reads a text: without case, spaces, signs except +, and "HONOR", even if half of that is there. */
const plain = (text) => text.toLowerCase().replace(/[^\p{L}\p{N}+]/gu, "").replace(/honor|^ho(no?)?$/g, "");

/** The text that is closest to what is sought: the same, or begins with it, or has it somewhere. */
function closest(texts, target) {
  return texts.map((text) => {
    const at = plain(text).indexOf(target);
    const rank = at > 0 ? 2 : plain(text) === target ? 0 : 1;
    return { text, rank: at < 0 ? Infinity : rank };
  }).sort((a, b) => a.rank - b.rank)[0];
}

/** The phones of all series that fit a text, closest first. What is found by a number shows it. */
function matches(text) {
  // Signs alone mean nothing
  if (!/[\p{L}\p{N}]/u.test(text)) return [];
  const target = plain(text);
  return catalog.flatMap((series) => series.phones.map((phone) => {
    const name = closest([phone.name], target);
    const number = closest(phone.numbers, target);
    const byNumber = number.rank < name.rank;
    return {
      name: phone.name,
      address: `${slug(series)}/${slug(phone)}`,
      small: byNumber ? number.text : undefined,
      // Of two that fit equally well, the name comes first
      rank: byNumber ? number.rank + 0.5 : name.rank,
    };
  })).filter((match) => match.rank < Infinity).sort((a, b) => a.rank - b.rank);
}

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
function tell(text, waiting = false) {
  const notice = $("notice");
  notice.toggleAttribute("data-loading", waiting);
  notice.textContent = text;
  notice.hidden = !text;
}

/** Draw the lists from a level on, and what follows from their picks. A search shows its matches instead. */
function render(from = 0) {
  const found = sought() ? matches(sought()) : undefined;
  const shown = found ? [{ items: catalog }, { items: found }] : steps;
  const [, phone, region, , , build] = picks();
  for (const [level, list] of LISTS.entries()) if (level >= from) fillList(list, shown[level]);
  $("twins").hidden = !steps[3]?.items[0].small;
  const [preload] = steps[5]?.items ?? [];
  $("example").textContent = preload?.build ?? "";
  $("hint").hidden = preload?.name === preload?.build;
  fillResult(phone, found ? undefined : build);
  main.toggleAttribute("data-opening", opening());
  main.toggleAttribute("data-search", Boolean(found));
  if (found) tell(found.length ? "" : "No phone found.");
  else if (loading()) tell("Loading", true);
  else tell(missing ? `${missing.name} did not load. Check your connection and pick it again.` : "");
  // The columns before a phone that is loading stay where they are
  if (!loading()) main.toggleAttribute("data-crowded", !$("number").hidden && !$("version").hidden);
  document.title = [phone && `HONOR ${phone.name}`, region?.name, build?.version].filter(Boolean).join(", ") || "HONOR firmware";
  const count = found?.length && `${found.length} ${found.length === 1 ? "phone" : "phones"}`;
  $("status").textContent = (found ? count : build && document.title) || "";
}

/** Long lists scroll. Bring the picks from a level on into view. */
function reveal(from) {
  if (stacked.matches) return;
  for (const { id } of LISTS.slice(from)) {
    $(id).querySelector(":checked")?.scrollIntoView({ block: "nearest" });
  }
}

/** Draw everything. The series names travel between the opening view and their column. */
async function draw() {
  const moves = opening() !== main.hasAttribute("data-opening");
  if (moves && document.startViewTransition && !document.hidden) await (movement ??= move());
  else render();
}

/** Draw as soon as the browser has its picture of the old view. The movement leads from that to the new one. */
async function move() {
  const frame = () => new Promise(requestAnimationFrame);
  // Chrome loses its picture of the old view when the address has just changed
  await frame();
  await frame();
  const transition = document.startViewTransition(() => {
    movement = undefined;
    render();
    scrollTo(0, 0);
  });
  await transition.ready.catch(() => {});
}

/** Take a path as far as it leads. What is behind a phone that has to load stays wanted. */
function take(target) {
  missing = undefined;
  steps = follow(target);
  wanted = loading() ? target : path();
  return wanted;
}

/** Every pick is a step in the browser history, except while the arrow keys walk through a list. */
async function go(target, walking = false) {
  const searched = Boolean(sought());
  const mine = take(target);
  // A pick ends the search. The way back leads to the lists, where a place among the matches means nothing.
  query.value = "";
  if (searched) scrollTo(0, 0);
  // First the address, so that the browser remembers how far the lists were scrolled
  writeAddress(walking ? "replaceState" : "pushState");
  await draw();
  // Something else may have been picked during the movement
  if (wanted !== mine) return;
  reveal(2);
  if (searched && target.length > 1) land($("model").querySelector(":checked"));
  arrive(2);
}

/** Move the focus from a match to the same phone in its list, and a far one into view among its neighbours. */
function land(pick) {
  landed = pick;
  pick.focus({ preventScroll: true });
  const far = pick.getBoundingClientRect().top > innerHeight;
  if (!stacked.matches) pick.scrollIntoView({ block: far ? "center" : "nearest" });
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
    missing = phone;
    render(1);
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
  const searched = Boolean(sought());
  // A match brings its series along
  const before = searched && level === 1 ? [] : wanted.slice(0, level);
  const start = [...before, ...target.value.split("/")];
  // The region stays picked when the next phone is sold there too. One that did not load keeps the whole path.
  const chosen = steps[2]?.items.length === 1 ? 2 : 3;
  const same = start.every((part, index) => part === wanted[index]);
  const kept = level === 1 ? wanted.slice(2, same ? undefined : chosen) : [];
  const keyboard = !searched && byKeyboard(target);
  go([...start, ...kept], keyboard && level in wanted);
  if (keyboard) return;
  for (const { id } of LISTS) $(id).removeAttribute("data-keyboard");
  // The list folds, which pulls the page up; continue from the picks. A movement does that by itself.
  if (!movement && (stacked.matches || level === 0)) scrollTo(0, 0);
});

/** Tapping the pick of a folded list opens it for another one, and tapping it again folds it. */
main.addEventListener("click", ({ target, detail }) => {
  // After a search, the pick looks as if the keyboard was in its list. The click of a key has no detail.
  const tapped = !byKeyboard(target) || (target === landed && detail);
  if (!stacked.matches || target.type !== "radio" || !tapped) return;
  const level = levelOf(target);
  // A list with a single entry has nothing else to offer
  if (target.value !== path()[level] || steps[level].items.length === 1) return;
  if (listOf(target).toggleAttribute("data-open")) target.scrollIntoView({ block: "center" });
});

/** A list stays unfolded while the keyboard is in it. That can move the focused entry out of view. */
document.addEventListener("focusin", ({ target }) => {
  if (target === landed) return;
  landed = undefined;
  // Nothing folds under a pointer that is about to click
  if (!byKeyboard(target)) return;
  for (const { id } of LISTS) $(id).toggleAttribute("data-keyboard", $(id).contains(target));
  target.scrollIntoView({ block: "nearest" });
});

/** Draw what is being written. Once there is nothing left of it, the picks are back. */
async function search() {
  if (!catalog.length) return;
  await draw();
  if (!sought()) reveal(2);
}

/** End the search without a pick. */
function clear() {
  query.value = "";
  query.focus();
  search();
}

query.addEventListener("input", search);
$("clear").addEventListener("click", clear);

/** Enter takes the first match. */
$("search").addEventListener("submit", async (event) => {
  event.preventDefault();
  // The matches of the last letter may not be drawn yet
  await search();
  if (sought()) $("model").querySelector("input")?.click();
});

/** During a search, arrow keys walk through the matches, Enter takes one, and Escape ends it without a pick. */
document.addEventListener("keydown", (event) => {
  const { key, target } = event;
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.isComposing) return;
  // In a folded list, the arrow keys would find nothing
  if (target === landed && key.startsWith("Arrow")) listOf(target).toggleAttribute("data-keyboard", true);
  if (!sought()) return;
  const stops = [query, ...$("model").querySelectorAll("input")];
  const at = stops.indexOf(target);
  // To the sides, the keys move the cursor in the search
  const step = { ArrowUp: -1, ArrowDown: 1, ArrowLeft: at && -1, ArrowRight: at && 1 }[key];
  if (key === "Escape") clear();
  else if (key === "Enter" && at > 0) stops[at].click();
  else if (step && at >= 0) stops[at + step]?.focus();
  else return;
  event.preventDefault();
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
  addEventListener("popstate", () => {
    query.value = "";
    readAddress();
  });
} else {
  $("search").hidden = true;
  tell("The list did not load. Check your connection and reload the page.");
}
