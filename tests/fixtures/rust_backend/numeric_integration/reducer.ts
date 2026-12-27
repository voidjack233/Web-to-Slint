import { checkedBump } from './helpers';

export type Metrics = { score: number; bonus: number | null; rank: number };
export type Row = { id: string; tag: string; metrics: Metrics };
export type State = {
  rows: Row[];
  selected: Row | null;
  scale: number;
  counter: number;
  activeTag: string;
  note: string;
};

export type Action =
  | { type: 'add'; id: string; tag: string; score: number; bonus: number | null; rank: number }
  | { type: 'update_bonus'; id: string; bonus: number | null }
  | { type: 'select'; row: Row | null }
  | { type: 'set_scale'; scale: number }
  | { type: 'bump_counter'; delta: number }
  | { type: 'set_tag'; tag: string }
  | { type: 'set_note'; note: string }
  | { type: 'remove'; id: string }
  | { type: 'reset' };

export function initState(baseScale: number): State {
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

export function reducer(state: State, action: Action): State {
  switch (action.type) {
    case 'add':
      return {
        ...state,
        rows: [
          ...state.rows,
          { id: action.id, tag: action.tag, metrics: { score: action.score, bonus: action.bonus, rank: action.rank } },
        ],
      };
    case 'update_bonus':
      return {
        ...state,
        rows: state.rows.map(row =>
          row.id === action.id
            ? { ...row, metrics: { ...row.metrics, bonus: action.bonus } }
            : row,
        ),
      };
    case 'select':
      return { ...state, selected: action.row };
    case 'set_scale':
      return { ...state, scale: action.scale };
    case 'bump_counter':
      return { ...state, counter: checkedBump(state.counter, action.delta) };
    case 'set_tag':
      return { ...state, activeTag: action.tag };
    case 'set_note':
      return { ...state, note: action.note };
    case 'remove':
      return { ...state, rows: state.rows.filter(row => row.id !== action.id) };
    case 'reset':
      return initState(1.5);
  }
}
