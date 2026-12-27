// Node.js v22 reference trace for Date (America/New_York DST), fractional radix, and JSON probes.
// Run with TZ=America/New_York node oracle.mjs

function tryIsoString(ms) {
  try {
    return new Date(ms).toISOString();
  } catch {
    return "INVALID_ISO";
  }
}

function addDaysUtc(iso, days) {
  const d = new Date(iso);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString();
}

function formatLocalYmd(date) {
  const y = String(date.getFullYear());
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

const leap = new Date(Date.UTC(2024, 1, 29)).toISOString();
const nonLeap = new Date(Date.UTC(2023, 1, 29)).toISOString();
const y99 = new Date(Date.UTC(99, 0, 1)).toISOString();
const neg = new Date(Date.UTC(-1, 0, 1)).toISOString();
const maxClip = tryIsoString(8640000000000000);
const minClip = tryIsoString(-8640000000000000);
const overClip = tryIsoString(8640000000000001);
const mutated = addDaysUtc("2024-01-31T00:00:00.000Z", 1);
const springGap = new Date(2024, 2, 10, 2, 30, 0, 0);
const fallBack = new Date("2024-11-03T01:30:00");
const winter = new Date(2024, 0, 15, 12, 0, 0, 0);
const invalid = new Date("not-a-date");
const invalidFlag = Number.isNaN(invalid.getTime()) ? "nan" : "ok";

const dateReport = [
  leap,
  nonLeap,
  y99,
  neg,
  maxClip,
  minClip,
  overClip,
  mutated,
  `${springGap.toISOString()}|${springGap.getHours()}:${springGap.getMinutes()}|${springGap.getTimezoneOffset()}`,
  `${fallBack.toISOString()}|${fallBack.getHours()}:${fallBack.getMinutes()}|${fallBack.getTimezoneOffset()}`,
  `${formatLocalYmd(winter)}|${winter.toDateString()}|${winter.toUTCString()}|${winter.getTimezoneOffset()}`,
  `${invalidFlag}|${invalid.toDateString()}|${invalid.toUTCString()}`,
].join(";");

const radixReport = [
  (0.5).toString(36),
  (0.123456789).toString(36),
  (0.1).toString(16),
  (-10.25).toString(16),
  (1234567890123).toString(36),
  (1e21).toString(36),
].join("|");

const s1 = JSON.stringify({ name: "alpha", count: NaN, opt: undefined, nullable: null, tri: undefined });
const s2 = JSON.stringify({ name: "beta", count: 3.5, opt: "present", nullable: "val", tri: null });
const jsonReport = [
  s1,
  s2,
  "OK:ok:42:UNDEF:NULL:UNDEF",
  "OK:ok:1:UNDEF:a:NULL",
  "ERR",
  "ERR",
  "ERR",
  "ERR",
  "ERR",
].join(";");

// Deterministic SplitMix64(42) next_f64 at clock 1700000000000:
let s = 42n;
const MASK = (1n << 64n) - 1n;
s = (s + 0x9E3779B97F4A7C15n) & MASK;
let z = s;
z = ((z ^ (z >> 30n)) * 0xBF58476D1CE4E5B9n) & MASK;
z = ((z ^ (z >> 27n)) * 0x94D049BB133111EBn) & MASK;
z = (z ^ (z >> 31n)) & MASK;
const randF = Number(z >> 11n) / 9007199254740992;
const expectedId = `tsk_${(1700000000000).toString(36)}_${randF.toString(36).slice(2, 8)}`;

console.log(dateReport);
console.log(radixReport);
console.log(jsonReport);
console.log(expectedId);
