import { useMemo, useReducer, useState } from 'react';

type TextPatch = { text?: string | null };

function makePatch(mode: string): TextPatch {
  if (mode === "omit") return {};
  if (mode === "undefined") return { text: undefined };
  if (mode === "null") return { text: null };
  return { text: mode };
}

function observeSpread(mode: string) {
  const patch = makePatch(mode);
  const copy = {...patch};
  const merged = {text: "base", ...copy};
  return `${Object.hasOwn(patch, "text")}:${Object.hasOwn(copy, "text")}:${merged.text === null ? "null" : merged.text ?? "undefined"}:${JSON.stringify(merged)}`;
}

function readText(raw: string) {
  const first = JSON.parse(raw);
  return first && typeof first.text === "string" ? first.text : "fallback";
}

function observeOrder(raw: string) {
  try {
    const patch = makePatch("present");
    const merged = {text: readText(raw), ...patch};
    return merged.text ?? "missing";
  } catch {
    return "caught";
  }
}

function readConfig(raw: string) {
  const fallback = { rows: [{ label: "fallback" }], marker: null };
  try {
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.enabled !== "boolean") return fallback;
    return { rows: [{ label: parsed.enabled ? "present" : null }], marker: null };
  } catch {
    return fallback;
  }
}

function parseEntries(raw: string): string {
  try {
    const value = JSON.parse(raw);
    if (!value || !Object.hasOwn(value, "entries") || !Array.isArray(value.entries)) return "fallback";
    const allowed = new Set(["alpha", "beta", "alpha"]);
    const labels = value.entries
      .filter(row => Boolean(row) && typeof row.name === "string")
      .map(row => {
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
  const scores: Record<string, {total: number}> = {};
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

function reducer(state: string, action: string): string {
  if (action === "state") return summarizeState();
  if (action === "omit" || action === "undefined" || action === "null" || action === "set") return observeSpread(action);
  if (action === "order-error") return observeOrder("{");
  if (action === "keep") return state;
  if (action === "bad-collation") {
    return ["1", "x"].toSorted((a, b) => a.localeCompare(b, "en-US")).join(",");
  }
  if (action === "convert") {
    const [year, month, day] = "2024-02-29".split("-").map(Number);
    const date = new Date(Date.UTC(year, month - 1, day));
    const numbers = " 0x20 | -0 |0b111|0O10|+Infinity|3.5e-2|inf|1e+|".split("|").map(Number);
    const [hex, negativeZero] = numbers;
    const formatted = date.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
    const config = readConfig('{"enabled":false}');
    return `${formatted}|${numbers.join(",")}|${hex ?? 0}|${1 / (negativeZero ?? 0)}|${/^\d{2}-\d{2}$/.test("12-34")}|${"123".split("").map(Number).join(",")}|${"".split("").length}|${config.rows[0].label ?? "none"}`;
  }
  return parseEntries(action);
}

type NestedRow = { key: string; metrics: { score: number; bonus: number | null } };
type NestedState = { rows: NestedRow[]; exact: string };
type NestedAction = { payload: { row: NestedRow; label?: string } };

function nestedReducer(state: NestedState, action: NestedAction): NestedState {
  const { row } = action.payload;
  const rows = state.rows.map(prev => prev.key === row.key
    ? { ...prev, metrics: { ...prev.metrics, ...row.metrics } }
    : prev);
  return {rows, exact: `${rows[0].metrics.score}:${row.metrics.bonus}:${action.payload.label ?? "omitted"}`};
}

function LookupLabel({text}: {text: string}) {
  return <p>{text}</p>;
}

export default function App() {
  const [value, dispatch] = useReducer(reducer, "");
  const [open, setOpen] = useState(true);
  const [nested, edit] = useReducer(nestedReducer, {
    rows: [{key: "row", metrics: {score: 0.5, bonus: 0.25}}], exact: "",
  });
  const index = useMemo(() => new Map([["selected", value]]), [value]);
  const keys = useMemo(() => Object.fromEntries([["result", value]]), [value]);
  return <main>
    <button onClick={() => dispatch("convert")}>Convert</button>
    <button onClick={() => { dispatch("state"); setOpen(false); }}>State</button>
    <button onClick={() => dispatch("omit")}>Omitted</button>
    <button onClick={() => dispatch("undefined")}>Undefined</button>
    <button onClick={() => dispatch("null")}>Null</button>
    <button onClick={() => dispatch("set")}>Present</button>
    <button onClick={() => dispatch("order-error")}>Spread failure</button>
    <button onClick={() => setOpen(true)}>Reopen</button>
    <button onClick={() => { dispatch("state"); dispatch("bad-collation"); setOpen(false); }}>Reject</button>
    <button onClick={() => { dispatch("keep"); setOpen(!open); }}>Close only</button>
    <button onClick={() => dispatch('{"entries":[null,{"name":" alpha!","flags":[" one ",false,"two"]},{"name":22},{"name":"beta"},{"name":"z"},{"name":"alpha"}]}')}>Load</button>
    <button onClick={() => dispatch('{"entries":[]}')}>Empty</button>
    <button onClick={() => dispatch('{"entries":{}}')}>Wrong shape</button>
    <button onClick={() => dispatch("{")}>Malformed</button>
    <button onClick={() => edit({payload: {row: {key: "row", metrics: {score: 16777217.125, bonus: null}}}})}>Nested</button>
    <LookupLabel text={index.get("selected") ?? "missing"} />
    <LookupLabel text={keys["result"] ?? "missing"} />
    <p>{nested.exact}</p>
    <p>{open ? "Open" : "Closed"}</p>
    <p>{value}</p>
  </main>;
}
