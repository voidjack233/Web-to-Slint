import { useReducer, useState } from 'react';

type Row = { id: string; metrics: { key: number; extra: number | null } };
type State = { rows: Row[] };
type Action =
  | { type: 'add'; id: string; key: number; extra: number | null }
  | { type: 'revise'; id: string; extra: number }
  | { type: 'delete'; id: string }
  | { type: 'clear' };

function reducer(state: State, action: Action): State {
  if (action.type === 'clear') return { rows: state.rows.filter(() => false) };
  if (action.type === 'delete') return { rows: state.rows.filter(row => row.id !== action.id) };
  if (action.type === 'revise') return {
    rows: state.rows.map(row => row.id === action.id
      ? { ...row, metrics: { ...row.metrics, extra: action.extra } }
      : row),
  };
  return { rows: [...state.rows, { id: action.id, metrics: { key: action.key, extra: action.extra } }] };
}

function hasNullExtra(rows: Row[]): boolean {
  const result = rows.map(row => row.metrics.extra).find(value => value === null);
  return result === null;
}

export default function App() {
  const [state, dispatch] = useReducer(reducer, {
    rows: [
      { id: 'A', metrics: { key: 16777217.125, extra: null } },
      { id: 'B', metrics: { key: -0, extra: 0.125 } },
      { id: 'C', metrics: { key: 0, extra: null } },
      { id: 'D', metrics: { key: Infinity, extra: -0.25 } },
      { id: 'E', metrics: { key: 16777217.125, extra: 0.10000000000000002 } },
    ],
  });
  const [samples, setSamples] = useState<number[]>([]);
  const [picked, setPicked] = useState(0);
  const [pickedExtra, setPickedExtra] = useState<number | null>(null);
  const [limit, setLimit] = useState(0);
  const lex = samples.toSorted();
  const sampleTotal = samples.reduce((acc, sample) => acc + sample, 0);
  const sorted = state.rows.toSorted((a, b) => a.metrics.key - b.metrics.key);
  const visible = sorted.filter(row => row.metrics.key >= limit);
  const projected = visible.map(row => ({ id: row.id, reading: row.metrics.key, extra: row.metrics.extra }));
  const total = sorted.reduce((acc, row) => acc + (row.metrics.extra ?? 0), 0);
  const first = sorted.find(row => row.metrics.extra);
  const index = sorted.findIndex(row => row.metrics.key === Infinity);
  const some = sorted.some(row => row.metrics.extra);
  const every = sorted.every(row => row.metrics.key >= 0);
  const labels = projected.map(row => row.id);
  return <main>
    <button onClick={() => setLimit(1)}>Filter</button>
    <button onClick={() => dispatch({ type: 'add', id: 'F', key: -Infinity, extra: -0.5 })}>Add</button>
    <button onClick={() => setSamples([1, 0.25, NaN, -0, Infinity])}>Equal samples</button>
    <button onClick={() => setSamples([1, 0.25, NaN, 0, Infinity])}>Positive zero</button>
    <button onClick={() => {
      setSamples([0.125]);
      dispatch({ type: 'add', id: 'bad', key: NaN, extra: null });
    }}>Reject NaN sort</button>
    <button onClick={() => dispatch({ type: 'clear' })}>Clear</button>
    {projected.map(row => <button key={row.id} onClick={() => { setPicked(row.reading); setPickedExtra(row.extra); }}>Pick {row.id}</button>)}
    <button onClick={() => setSamples(previous => previous.concat([1, 0.25, NaN, -0, Infinity]))}>Seed samples</button>
    <button onClick={() => dispatch({ type: 'revise', id: 'E', extra: 0.30000000000000004 })}>Update nested</button>
    <button onClick={() => dispatch({ type: 'delete', id: 'A' })}>Delete A</button>
    <p>{`${picked}|${1 / picked}|${total}|${first?.id ?? "none"}|${index}|${some}|${every}|${Number.isNaN(sampleTotal)}|${projected.length}|${lex.length}|${hasNullExtra(state.rows)}|${String(pickedExtra)}`}</p>
    {projected.map((row, i) => <div key={row.id}>
      {labels.map((label, i) => <button key={label} onClick={() => {
        setPicked(row.reading + (label === "D" ? 1 : 0));
        setPickedExtra(row.extra);
      }}>Pair {i}</button>)}
    </div>)}
  </main>;
}
