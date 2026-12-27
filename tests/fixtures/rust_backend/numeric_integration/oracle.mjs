function weightedScore(score, bonus, factor) {
  const b = bonus ?? 0;
  const adjusted = b + Math.sign(score) * 0.5;
  const mag = Math.sqrt(Math.max(0, Math.abs(factor))) + Math.pow(2, 2) * 0;
  return Math.round(Math.trunc(adjusted * 4) / 4 + b ** 2 + mag * 0.25);
}

function classifyNumber(x) {
  return (
    (Number.isNaN(x) ? 'N' : '') +
    (Number.isFinite(x) ? 'F' : '') +
    (Number.isInteger(x) ? 'I' : '') +
    (Number.isSafeInteger(x) ? 'S' : '') +
    (x ? 'T' : 'f')
  );
}

function initState(baseScale) {
  return {
    rows: [
      { id: 'A', tag: 'hi', metrics: { score: 16777217.125, bonus: null, rank: 1 } },
      { id: 'B', tag: 'lo', metrics: { score: -0, bonus: 0.125, rank: 2 } },
      { id: 'C', tag: 'lo', metrics: { score: 0, bonus: null, rank: 3 } },
      { id: 'D', tag: 'hi', metrics: { score: Infinity, bonus: -0.25, rank: 4 } },
      { id: 'E', tag: 'hi', metrics: { score: 16777217.25, bonus: 0.10000000000000002, rank: 5 } },
      { id: 'F', tag: 'lo', metrics: { score: -Infinity, bonus: 0.5, rank: 6 } },
    ],
    selected: null,
    scale: baseScale,
    counter: 0,
    activeTag: 'all',
    note: 'init',
  };
}

let state = initState(1.5);
let minScore = 0;
let desc = false;
let step = 2;
const big = 2000000000;

function view() {
  const effectiveMin = minScore + step / 4;
  const bigHalf = (big + big) / 2;
  const sorted = state.rows.toSorted((a, b) =>
    desc ? b.metrics.score - a.metrics.score : a.metrics.score - b.metrics.score,
  );
  const filtered = sorted.filter(
    r => r.metrics.score >= effectiveMin && (state.activeTag === 'all' || r.tag === state.activeTag),
  );
  const projected = filtered.map(r => ({
    id: r.id,
    tag: r.tag,
    score: r.metrics.score,
    weighted: weightedScore(r.metrics.score, r.metrics.bonus, state.scale),
    bonus: r.metrics.bonus,
  }));
  const totalWeighted = projected.reduce((acc, r) => acc + r.weighted, 0);
  const firstWithBonus = projected.find(r => r.bonus !== null);
  const infIdx = sorted.findIndex(r => r.metrics.score === Infinity);
  const anyBonus = filtered.some(r => r.metrics.bonus);
  const allNonNeg = filtered.every(r => r.metrics.score >= 0);
  const indices = projected.map((_r, i) => i);
  const box = state.selected !== null ? { score: state.selected.metrics.score } : { score: state.scale };
  const isSelectedZero = box.score === 0;
  console.log([
    state.scale,
    1 / state.scale,
    classifyNumber(state.scale),
    bigHalf,
    isSelectedZero,
    totalWeighted,
    firstWithBonus ? firstWithBonus.id : 'none',
    infIdx,
    anyBonus,
    allNonNeg,
    projected.length,
    indices.length,
    state.selected ? state.selected.id : 'none',
    state.selected ? state.selected.metrics.score : -1,
    state.counter,
    state.note,
  ].join('|'));
  return projected;
}

view();
// Boost
{
  const snap = state.scale;
  const d = step * 2;
  if (state.counter >= 0) {
    state = { ...state, scale: snap + d / 4, counter: state.counter + d };
  }
}
view();
// Show all
minScore = -Infinity;
view();
// Pick B (score: -0)
{
  const row = view_silent().find(r => r.id === 'B');
  state = { ...state, selected: { id: row.id, tag: row.tag, metrics: { score: row.score, bonus: row.bonus, rank: 0 } } };
}
function view_silent() {
  const effectiveMin = minScore + step / 4;
  const sorted = state.rows.toSorted((a, b) =>
    desc ? b.metrics.score - a.metrics.score : a.metrics.score - b.metrics.score,
  );
  const filtered = sorted.filter(
    r => r.metrics.score >= effectiveMin && (state.activeTag === 'all' || r.tag === state.activeTag),
  );
  return filtered.map(r => ({
    id: r.id,
    tag: r.tag,
    score: r.metrics.score,
    weighted: weightedScore(r.metrics.score, r.metrics.bonus, state.scale),
    bonus: r.metrics.bonus,
  }));
}
view();
// Toggle sort (desc = true)
desc = !desc;
view();
// Pick E (score: 16777217.25)
{
  const row = view_silent().find(r => r.id === 'E');
  state = { ...state, selected: { id: row.id, tag: row.tag, metrics: { score: row.score, bonus: row.bonus, rank: 0 } } };
}
view();
// Pick A (score: 16777217.125)
{
  const row = view_silent().find(r => r.id === 'A');
  state = { ...state, selected: { id: row.id, tag: row.tag, metrics: { score: row.score, bonus: row.bonus, rank: 0 } } };
}
view();
// Child A (adds A_c with score = 16777217.125 + 2)
{
  const row = view_silent().find(r => r.id === 'A');
  state = {
    ...state,
    rows: [...state.rows, { id: `${row.id}_c`, tag: row.tag, metrics: { score: row.score + step, bonus: row.bonus, rank: step } }],
  };
}
view();
// Standalone (bump_counter by step)
state = { ...state, counter: state.counter + step };
view();
// Update note (unrelated field)
state = { ...state, note: 'v2' };
view();
// Scale neg zero
state = { ...state, scale: -0 };
view();
// Scale pos zero
state = { ...state, scale: 0 };
view();
// Scale NaN
state = { ...state, scale: NaN };
view();
// Toggle tag ('hi')
state = { ...state, activeTag: 'hi' };
view();
// Update E bonus
state = {
  ...state,
  rows: state.rows.map(r => (r.id === 'E' ? { ...r, metrics: { ...r.metrics, bonus: 0.30000000000000004 } } : r)),
};
view();
// Remove A
state = { ...state, rows: state.rows.filter(r => r.id !== 'A') };
view();
