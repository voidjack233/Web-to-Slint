import { useMemo, useReducer } from 'react';
import { formatSummary, readConditional, readNestedMeta, readNoteLabel } from './helpers';

function semReducer(state, action) {
  switch (action.type) {
    case 'REM':
      return { ...state, num: action.lhs % action.rhs };
    case 'ABS':
      return { ...state, num: Math.abs(action.val) };
    case 'TEXT':
      return { ...state, text: action.text, rep: action.rep };
    case 'BAD_EMPTY':
      return { ...state, text: state.text.replaceAll('', action.rep) };
    case 'META_TAG':
      return { ...state, meta: { ...state.meta, tag: action.tag } };
    case 'META_TOGGLE':
      return { ...state, meta: { ...state.meta, flags: { active: !state.meta.flags.active } } };
    case 'NOTE':
      return { ...state, note: action.note };
    case 'USE_ALT':
      return { ...state, useAlt: action.useAlt };
    case 'SET_BRANCH':
      return { ...state, alt: action.alt, primary: action.primary };
    case 'UNRELATED':
      return { ...state, unrelated: state.unrelated + 1 };
    default:
      return state;
  }
}

export default function App() {
  const [ws, dispatch] = useReducer(semReducer, {
    num: 0,
    text: '😀a',
    rep: '$$',
    meta: { tag: 'v1', flags: { active: true } },
    note: 'init',
    useAlt: false,
    alt: 'A1',
    primary: 'P1',
    unrelated: 0,
  });

  const summary = useMemo(() => formatSummary(ws), [ws.text, ws.rep]);
  const metaOut = useMemo(() => readNestedMeta(ws), [ws.meta]);
  const noteOut = useMemo(() => readNoteLabel(ws), [ws.note]);
  const branchOut = useMemo(() => readConditional(ws), [ws.useAlt, ws.alt, ws.primary]);

  return (
    <main>
      <button onClick={() => dispatch({ type: 'REM', lhs: -7, rhs: 3 })}>Rem -7 3</button>
      <button onClick={() => dispatch({ type: 'REM', lhs: 7, rhs: -3 })}>Rem 7 -3</button>
      <button onClick={() => dispatch({ type: 'REM', lhs: -2147483648, rhs: -1 })}>Rem min -1</button>
      <button onClick={() => dispatch({ type: 'REM', lhs: 5, rhs: 0 })}>Rem zero</button>
      <button onClick={() => dispatch({ type: 'ABS', val: -5 })}>Abs -5</button>
      <button onClick={() => dispatch({ type: 'ABS', val: -2147483648 })}>Abs min</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: 'ΟΔΥΣΣΕΥΣ', rep: 'x' })}>Text greek</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: 'İ', rep: 'x' })}>Text turkish</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: '\uFEFF\u3000hi\u2028', rep: 'x' })}>Text trim ws</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: '\u0085hi\u180E', rep: 'x' })}>Text trim keep</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: 'aba', rep: '$$' })}>Text dollar</button>
      <button onClick={() => dispatch({ type: 'TEXT', text: 'aba', rep: '$&!' })}>Text match</button>
      <button onClick={() => { dispatch({ type: 'TEXT', text: '😀', rep: 'x' }); dispatch({ type: 'BAD_EMPTY', rep: '-' }); }}>Text bad empty</button>
      <button onClick={() => dispatch({ type: 'META_TAG', tag: 'v2' })}>Meta tag</button>
      <button onClick={() => dispatch({ type: 'META_TOGGLE' })}>Meta toggle</button>
      <button onClick={() => dispatch({ type: 'NOTE', note: null })}>Note null</button>
      <button onClick={() => dispatch({ type: 'NOTE', note: 'hi' })}>Note hi</button>
      <button onClick={() => dispatch({ type: 'NOTE', note: undefined })}>Note undef</button>
      <button onClick={() => dispatch({ type: 'USE_ALT', useAlt: true })}>Use alt</button>
      <button onClick={() => dispatch({ type: 'SET_BRANCH', alt: 'A2', primary: 'P2' })}>Set branch</button>
      <button onClick={() => dispatch({ type: 'UNRELATED' })}>Unrelated</button>
      <p>Num {ws.num}</p>
      <p>Sum {summary}</p>
      <p>Meta {metaOut}</p>
      <p>Note {noteOut}</p>
      <p>Branch {branchOut}</p>
      <p>Unrel {ws.unrelated}</p>
    </main>
  );
}
