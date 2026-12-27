import { useMemo, useReducer, useState } from 'react';
import { Controls } from './Controls';
import { checkedBump, pickBetterScoreIsZero, scalePair, weightedScore } from './helpers';
import { initState, reducer } from './reducer';

export default function App() {
  const [state, dispatch] = useReducer(reducer, 1.5, initState);
  const [minScore, setMinScore] = useState(0);
  const [desc, setDesc] = useState(false);
  const [step, setStep] = useState(2);
  const [big] = useState(2000000000);
  const [panelOpen, setPanelOpen] = useState(false);

  const doubledStep = useMemo(() => step * 2, [step]);
  const canBoost = useMemo(() => state.counter >= 0, [state.counter]);
  const effectiveMin = minScore + step / 4;
  const bigHalf = scalePair(big, big);

  const sorted = useMemo(
    () => state.rows.toSorted((a, b) => (desc ? b.metrics.score - a.metrics.score : a.metrics.score - b.metrics.score)),
    [state.rows, desc],
  );
  const filtered = useMemo(
    () => sorted.filter(r => r.metrics.score >= effectiveMin && (state.activeTag === 'all' || r.tag === state.activeTag)),
    [sorted, effectiveMin, state.activeTag],
  );
  const projected = useMemo(
    () => filtered.map(r => ({
      id: r.id,
      tag: r.tag,
      score: r.metrics.score,
      weighted: weightedScore(r.metrics.score, r.metrics.bonus, state.scale),
      bonus: r.metrics.bonus,
    })),
    [filtered, state.scale],
  );
  const totalWeighted = useMemo(() => projected.reduce((acc, r) => acc + r.weighted, 0), [projected]);
  const firstWithBonus = useMemo(() => projected.find(r => r.bonus !== null), [projected]);
  const infIdx = useMemo(() => sorted.findIndex(r => r.metrics.score === Infinity), [sorted]);
  const anyBonus = useMemo(() => filtered.some(r => r.metrics.bonus), [filtered]);
  const allNonNeg = useMemo(() => filtered.every(r => r.metrics.score >= 0), [filtered]);
  const indices = useMemo(() => projected.map((_r, i) => i), [projected]);

  const isSelectedZero = pickBetterScoreIsZero(
    state.selected !== null,
    { score: state.selected?.metrics.score ?? 1.5 },
    { score: state.scale },
  );

  return (
    <main>
      <button onClick={() => {
        const snap = state.scale;
        const d = doubledStep;
        if (canBoost) {
          dispatch({ type: 'set_scale', scale: snap + d / 4 });
          dispatch({ type: 'bump_counter', delta: d });
        }
      }}>Boost</button>
      <button onClick={() => setDesc(d => !d)}>Toggle sort</button>
      <button onClick={() => dispatch({ type: 'set_tag', tag: state.activeTag === 'all' ? 'hi' : 'all' })}>Toggle tag</button>
      <button onClick={() => setMinScore(-Infinity)}>Show all</button>
      <button onClick={() => setMinScore(0)}>Min zero</button>
      <button onClick={() => dispatch({ type: 'set_scale', scale: -0 })}>Scale neg zero</button>
      <button onClick={() => dispatch({ type: 'set_scale', scale: 0 })}>Scale pos zero</button>
      <button onClick={() => dispatch({ type: 'set_scale', scale: NaN })}>Scale NaN</button>
      <button onClick={() => dispatch({ type: 'set_note', note: 'v2' })}>Update note</button>
      <button onClick={() => setPanelOpen(p => !p)}>Toggle panel</button>
      <button onClick={() => {
        setMinScore(5);
        dispatch({ type: 'add', id: 'BAD', tag: 'hi', score: NaN, bonus: null, rank: 99 });
      }}>Fail NaN</button>
      <button onClick={() => {
        dispatch({ type: 'set_note', note: 'transient' });
        setStep(s => checkedBump(s, 2147483647));
      }}>Fail overflow</button>
      <button onClick={() => dispatch({ type: 'update_bonus', id: 'E', bonus: 0.30000000000000004 })}>Update E bonus</button>
      <button onClick={() => dispatch({ type: 'remove', id: 'A' })}>Remove A</button>
      <button onClick={() => setStep(s => s + 1)}>Inc step</button>
      <Controls label="Standalone" step={step} onTrigger={delta => dispatch({ type: 'bump_counter', delta })} />
      {projected.map(row => (
        <div key={row.id}>
          <button onClick={() => dispatch({
            type: 'select',
            row: { id: row.id, tag: row.tag, metrics: { score: row.score, bonus: row.bonus, rank: 0 } },
          })}>Pick {row.id}</button>
          <Controls
            label={`Child ${row.id}`}
            step={step}
            onTrigger={delta => dispatch({
              type: 'add',
              id: `${row.id}_c`,
              tag: row.tag,
              score: row.score + delta,
              bonus: row.bonus,
              rank: delta,
            })}
          />
        </div>
      ))}
      <p>{`${doubledStep}`}</p>
      <p>{`${canBoost}`}</p>
      <p>{`${panelOpen ? 'open' : 'closed'}`}</p>
      <p>{`${state.scale}|${1 / state.scale}|${(Number.isNaN(state.scale) ? 'N' : '') + (Number.isFinite(state.scale) ? 'F' : '') + (Number.isInteger(state.scale) ? 'I' : '') + (Number.isSafeInteger(state.scale) ? 'S' : '') + (state.scale ? 'T' : 'f')}|${bigHalf}|${isSelectedZero}|${totalWeighted}|${firstWithBonus?.id ?? 'none'}|${infIdx}|${anyBonus}|${allNonNeg}|${projected.length}|${indices.length}|${state.selected?.id ?? 'none'}|${state.selected?.metrics.score ?? -1}|${state.counter}|${state.note}`}</p>
    </main>
  );
}
