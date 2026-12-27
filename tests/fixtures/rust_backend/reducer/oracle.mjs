function normalizeTitle(raw) {
  return raw.trim();
}
function isValidTitle(raw) {
  const c = normalizeTitle(raw);
  return c.length > 0 && c.length <= 32;
}
function createInitialWorkspace(seed) {
  return {
    tasks: [
      { id: 1, title: 'Alpha', done: false, subtasks: [{ id: 101, label: 'Sub A', done: false }] },
      { id: 2, title: 'Beta', done: true, subtasks: [] },
    ],
    onlyOpen: false,
    count: seed,
    nextId: 3,
    note: 'init',
    lastNote: undefined,
  };
}
function workspaceReducer(state, action) {
  switch (action.type) {
    case 'ADD':
      if (!isValidTitle(action.title)) return state;
      return {
        ...state,
        tasks: [...state.tasks, { id: state.nextId, title: normalizeTitle(action.title), done: false, subtasks: [] }],
        nextId: state.nextId + 1,
        note: action.note,
      };
    case 'TOGGLE':
      return { ...state, tasks: state.tasks.map(t => (t.id === action.id ? { ...t, done: !t.done } : t)) };
    case 'REMOVE':
      return { ...state, tasks: state.tasks.filter(t => t.id !== action.id) };
    case 'ADD_SUBTASK':
      if (!isValidTitle(action.label)) return state;
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId
            ? { ...t, subtasks: [...t.subtasks, { id: state.nextId * 10, label: normalizeTitle(action.label), done: false }] }
            : t
        ),
        nextId: state.nextId + 1,
      };
    case 'TOGGLE_SUBTASK':
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId
            ? { ...t, subtasks: t.subtasks.map(s => (s.id === action.subtaskId ? { ...s, done: !s.done } : s)) }
            : t
        ),
      };
    case 'DELETE_SUBTASK':
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId ? { ...t, subtasks: t.subtasks.filter(s => s.id !== action.subtaskId) } : t
        ),
      };
    case 'SET_FILTER':
      return { ...state, onlyOpen: action.onlyOpen };
    case 'SET_NOTE':
      return { ...state, note: action.note, lastNote: action.lastNote };
    case 'CLEAR_NOTE':
    case 'RESET_NOTE':
      return { ...state, note: null, lastNote: null };
    case 'INC':
      return { ...state, count: state.count + 1 };
    case 'ADD_COUNT':
      return { ...state, count: state.count + action.amount };
    case 'RESET':
      return createInitialWorkspace(action.seed);
    default:
      return state;
  }
}
function stepReducer(state, action) {
  switch (action.type) {
    case 'add': return { step: state.step + action.amount };
    case 'reset': return { step: 0 };
    default: return state;
  }
}

let ws = createInitialWorkspace(10);
let stepState = { step: 2 };

function emit() {
  const visible = ws.tasks
    .filter(t => !ws.onlyOpen || !t.done)
    .map(t => `${t.id}:${t.title}:${t.done}:${t.subtasks.length}`);
  const done = ws.tasks.reduce((a, t) => a + (t.done ? 1 : 0), 0);
  const open = ws.tasks.filter(t => !t.done).length;
  const note = ws.note === null ? 'NULL' : ws.note;
  const last = ws.lastNote === undefined ? 'UNDEF' : ws.lastNote === null ? 'NULL' : ws.lastNote;
  console.log([ws.count, stepState.step, done, `${open}/${ws.tasks.length}`, note, last, visible.join(',')].join('|'));
}

emit();
ws = workspaceReducer(ws, { type: 'INC' });
ws = workspaceReducer(ws, { type: 'INC' });
emit();
const snap = ws.count;
ws = workspaceReducer(ws, { type: 'ADD_COUNT', amount: snap });
ws = workspaceReducer(ws, { type: 'INC' });
emit();
ws = workspaceReducer(ws, { type: 'ADD', title: 'Delta', note: null });
emit();
ws = workspaceReducer(ws, { type: 'ADD', title: '  Gamma  ', note: 'from-child' });
emit();
ws = workspaceReducer(ws, { type: 'ADD', title: '   ', note: null });
emit();
ws = workspaceReducer(ws, { type: 'ADD_SUBTASK', taskId: 1, label: 'Sub B' });
emit();
ws = workspaceReducer(ws, { type: 'TOGGLE_SUBTASK', taskId: 1, subtaskId: 101 });
emit();
ws = workspaceReducer(ws, { type: 'DELETE_SUBTASK', taskId: 1, subtaskId: 101 });
emit();
ws = workspaceReducer(ws, { type: 'SET_FILTER', onlyOpen: true });
emit();
ws = workspaceReducer(ws, { type: 'SET_NOTE', note: 'hi', lastNote: 'prev' });
emit();
ws = workspaceReducer(ws, { type: 'CLEAR_NOTE' });
emit();
ws = workspaceReducer(ws, { type: 'UNKNOWN' });
emit();
// Overflow transaction rejected by Rust before publication.
emit();
ws = workspaceReducer(ws, { type: 'TOGGLE', id: 1 });
emit();
ws = workspaceReducer(ws, { type: 'SET_FILTER', onlyOpen: false });
emit();
ws = workspaceReducer(ws, { type: 'REMOVE', id: 2 });
emit();
stepState = stepReducer(stepState, { type: 'add', amount: 3 });
emit();
stepState = stepReducer(stepState, { type: 'reset', amount: 0 });
emit();
ws = workspaceReducer(ws, { type: 'RESET', seed: 5 });
emit();
