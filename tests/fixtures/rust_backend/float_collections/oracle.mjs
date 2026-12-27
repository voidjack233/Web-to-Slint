let rows = [
  { id: 'A', key: 16777217.125, extra: null },
  { id: 'B', key: -0, extra: 0.125 },
  { id: 'C', key: 0, extra: null },
  { id: 'D', key: Infinity, extra: -0.25 },
  { id: 'E', key: 16777217.125, extra: 0.10000000000000002 },
];
let samples = [];
let picked = 0;
let pickedExtra = null;
let limit = 0;
function trace() {
  const sorted = rows.toSorted((a, b) => a.key - b.key);
  const visible = sorted.filter(row => row.key >= limit);
  console.log([
    picked, 1 / picked, sorted.reduce((acc, row) => acc + (row.extra ?? 0), 0),
    sorted.find(row => row.extra)?.id ?? 'none', sorted.findIndex(row => row.key === Infinity),
    sorted.some(row => row.extra), sorted.every(row => row.key >= 0),
    Number.isNaN(samples.reduce((acc, sample) => acc + sample, 0)),
    visible.length, samples.length, rows.map(row => row.extra).find(value => value === null) === null, String(pickedExtra),
  ].join('|'));
  console.log(visible.map(row => row.id).join(','));
  console.log(samples.toSorted().map(sample => Object.is(sample, -0) ? '-0' : String(sample)).join(','));
}
trace();
samples = [1, 0.25, NaN, -0, Infinity];
trace();
picked = rows[0].key;
pickedExtra = rows[0].extra;
trace();
picked = rows[1].key;
pickedExtra = rows[1].extra;
trace();
limit = 1;
trace();
rows = [...rows, { id: 'F', key: -Infinity, extra: -0.5 }];
trace();
rows = rows.map(row => row.id === "E" ? { ...row, extra: 0.30000000000000004 } : row);
trace();
samples = [1, 0.25, NaN, -0, Infinity];
trace();
samples = [1, 0.25, NaN, 0, Infinity];
trace();
rows = rows.filter(row => row.id !== 'A');
trace();
const pickedRow = rows.find(row => row.id === 'E');
picked = pickedRow.key + 1;
pickedExtra = pickedRow.extra;
trace();
rows = [];
trace();
