function makePatch(mode) {
  if (mode === "omit") return {};
  if (mode === "undefined") return { text: undefined };
  if (mode === "null") return { text: null };
  return { text: mode };
}

function observeSpread(mode) {
  const patch = makePatch(mode);
  const copy = {...patch};
  const merged = {text: "base", ...copy};
  return `${Object.hasOwn(patch, "text")}:${Object.hasOwn(copy, "text")}:${merged.text === null ? "null" : merged.text ?? "undefined"}:${JSON.stringify(merged)}`;
}

function readText(raw) {
  const first = JSON.parse(raw);
  return first && typeof first.text === "string" ? first.text : "fallback";
}

function observeOrder(raw) {
  try {
    const patch = makePatch("present");
    const merged = {text: readText(raw), ...patch};
    return merged.text ?? "missing";
  } catch {
    return "caught";
  }
}

function readConfig(raw) {
  const fallback = { rows: [{ label: "fallback" }], marker: null };
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.enabled !== "boolean") return fallback;
    return { rows: [{ label: parsed.enabled ? "present" : null }], marker: null };
  } catch {
    return fallback;
  }
}

function parseEntries(raw) {
  try {
    const value = JSON.parse(raw);
    if (!value || !Object.hasOwn(value, "entries") || !Array.isArray(value.entries)) return "fallback";
    const allowed = new Set(["alpha", "beta", "alpha"]);
    const labels = value.entries.filter(row => Boolean(row) && typeof row.name === "string").map(row => {
      const label = row.name.trim().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
      return allowed.has(label) ? label : "other";
    });
    const positions = new Map(labels.map((label, index) => [label, index]));
    const nested = value.entries
      .filter(row => Boolean(row) && Array.isArray(row.flags))
      .map(row => ({
        flags: row.flags.filter(flag => typeof flag === "string").map(flag => flag.trim()),
      }));
    return `${allowed.size}:${labels.join(",")}:${positions.get("alpha") ?? -1}:${positions.size}:${nested[0].flags.join("+")}`;
  } catch {
    return "fallback";
  }
}
function summarizeState() {
  const scores = {};
  const lookup = new Map([["a", 0.5], ["unused", 4.5]]);
  const chosen = new Set([NaN, -0, 3]);
  let size = 0;
  for (const row of [{key: "a", points: [2, 3]}, {key: "b", points: [1]}, {key: "a", points: [4]}]) {
    if (!scores[row.key]) scores[row.key] = { total: 0 };
    for (const point of row.points) {
      scores[row.key].total += point;
      size++;
    }
    lookup.set(row.key, scores[row.key].total);
  }
  lookup.delete("unused");
  chosen.delete(NaN);
  chosen.add(0);
  chosen.add(9);
  delete scores["b"];
  const ready = Object.fromEntries([["ok", true]]);
  const original = [{ id: "a" }, { id: "b" }];
  const next = [...original];
  next.splice(-1, 0, { id: "new" });
  const decimal = ["10", "02", "2", "1", "", "000"].toSorted(
    (a, b) => a.localeCompare(b, "en-US", { numeric: true })
  );
  return `${size}:${scores["a"].total}:${!scores["b"]}:${lookup.get("a") ?? 0}:${lookup.size}:${chosen.has(NaN)}:${chosen.size}:${Object.hasOwn(ready, "ok")}:${original.length}:${next.map(row => row.id).join(",")}:${decimal.join(",")}`;
}

const [year, month, day] = "2024-02-29".split("-").map(Number);
const date = new Date(Date.UTC(year, month - 1, day));
const numbers = " 0x20 | -0 |0b111|0O10|+Infinity|3.5e-2|inf|1e+|".split("|").map(Number);
const [hex, negativeZero] = numbers;
const formatted = date.toLocaleDateString("en-US", {month: "short", day: "numeric", timeZone: "UTC"});
const config = readConfig('{"enabled":false}');
console.log(`${formatted}|${numbers.join(",")}|${hex ?? 0}|${1 / (negativeZero ?? 0)}|${/^\d{2}-\d{2}$/.test("12-34")}|${"123".split("").map(Number).join(",")}|${"".split("").length}|${config.rows[0].label ?? "none"}`);
console.log(summarizeState());
for (const mode of ["omit", "undefined", "null", "set"]) console.log(observeSpread(mode));
console.log(observeOrder("{"));
for (const raw of ['{"entries":[null,{"name":" alpha!","flags":[" one ",false,"two"]},{"name":22},{"name":"beta"},{"name":"z"},{"name":"alpha"}]}','{"entries":[]}', '{"entries":{}}','{']) {
  console.log(parseEntries(raw));
}
const originalRows = [{key: "row", metrics: {score: 0.5, bonus: 0.25}}];
const action = {payload: {row: {key: "row", metrics: {score: 16777217.125, bonus: null}}}};
const updatedRows = originalRows.map(prev => prev.key === action.payload.row.key
  ? {...prev, metrics: {...prev.metrics, ...action.payload.row.metrics}}
  : prev);
console.log(`${updatedRows[0].metrics.score}:${action.payload.row.metrics.bonus}:${action.payload.label ?? "omitted"}`);
