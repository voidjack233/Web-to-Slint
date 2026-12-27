import { useReducer, useState } from 'react';
import { checkedSum, choose, halfSum, mix } from './helpers';

type Stats = { inner: { total: number }; optional: number | null };
type Action = { type: 'delta'; delta: number | null } | { type: 'copy'; copy: { value: number } };
function reducer(state: Stats, action: Action): Stats {
  if (action.type === 'copy') return { inner: state.inner, optional: action.copy.value };
  return {
    inner: { total: mix(state.inner.total, action.delta ?? 0) },
    optional: action.delta,
  };
}

function ExactInput({ onPick }: { onPick: (payload: { value: number }) => void }) {
  return <button onClick={() => onPick({ value: 16777217 })}>Exact callback</button>;
}

export default function App() {
  const [amount, setAmount] = useState<number>(0);
  const [big, setBig] = useState(2000000000);
  const [show, setShow] = useState(false);
  const [stats, dispatch] = useReducer(reducer, { inner: { total: 0 }, optional: null });
  const half = halfSum(big, big);
  const mixed = choose(stats.inner.total + amount, !!amount);
  const reciprocal = 1 / amount;
  return <main>
    <button onClick={() => {
      setAmount(previous => {
        const next = mix(previous, 0.2);
        return next;
      });
      dispatch({ type: 'delta', delta: 0.1 });
    }}>Step</button>
    <button onClick={() => setAmount(mixed)}>Use derived</button>
    <button onClick={() => dispatch({ type: 'copy', copy: { value: mixed } })}>Copy derived</button>
    <ExactInput onPick={payload => { setAmount(payload.value); dispatch({ type: 'copy', copy: payload }); }} />
    <button onClick={() => {
      setAmount(-0);
      dispatch({ type: 'delta', delta: null });
    }}>Negative zero</button>
    <button onClick={() => setAmount(NaN)}>NaN</button>
    <button onClick={() => setAmount(Infinity)}>Infinity</button>
    <button onClick={() => setBig(previous => previous + 2000000000)}>Checked overflow</button>
    <p>{`${amount}|${stats.inner.total}|${stats.optional != null ? String(stats.optional) : "none"}|${mixed}|${half}|${reciprocal}|${Number.isNaN(amount)}|${Number.isFinite(amount)}|${Number.isInteger(amount)}|${Number.isSafeInteger(amount)}|${amount ? "yes" : "no"}|${Number.isFinite(stats.optional)}|${Number.isFinite(String(amount))}`}</p>
    <p>{`${9007199254740993}|${1.25e-7}|${Math.PI}|${Number.MIN_VALUE}|${Math.round(-0.5)}|${1 / Math.sign(-0)}|${Math.min()}|${Math.max()}|${Math.floor(2.75)}|${Math.ceil(-2.75)}|${Math.trunc(-2.75)}|${Math.sqrt(2.25)}|${Math.abs(-1.5)}|${Math.pow(2, 0.5)}|${2 ** 0.5}`}</p>
    <div style={{ width: 120 + stats.inner.total, opacity: 1 / 2 }}>Numeric styling</div>
    <button onClick={() => setShow(true)}>Open guarded calculation</button>
    {show ? <p>{checkedSum(big, big) + amount}</p> : <p>Guard closed</p>}
  </main>;
}
