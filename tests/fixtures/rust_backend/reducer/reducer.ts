import { isValidTitle, normalizeTitle } from './utils';

export function createInitialWorkspace(seed) {
  return {
    tasks: [
      {
        id: 1,
        title: 'Alpha',
        done: false,
        subtasks: [{ id: 101, label: 'Sub A', done: false }],
      },
      {
        id: 2,
        title: 'Beta',
        done: true,
        subtasks: [],
      },
    ],
    onlyOpen: false,
    count: seed,
    nextId: 3,
    note: 'init',
    lastNote: undefined,
  };
}

export function workspaceReducer(state, action) {
  switch (action.type) {
    case 'ADD': {
      if (!isValidTitle(action.title)) return state;
      return {
        ...state,
        tasks: [
          ...state.tasks,
          {
            id: state.nextId,
            title: normalizeTitle(action.title),
            done: false,
            subtasks: [],
          },
        ],
        nextId: state.nextId + 1,
        note: action.note,
      };
    }
    case 'TOGGLE':
      return {
        ...state,
        tasks: state.tasks.map(t => (t.id === action.id ? { ...t, done: !t.done } : t)),
      };
    case 'REMOVE':
      return {
        ...state,
        tasks: state.tasks.filter(t => t.id !== action.id),
      };
    case 'ADD_SUBTASK': {
      if (!isValidTitle(action.label)) return state;
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId
            ? {
                ...t,
                subtasks: [...t.subtasks, { id: state.nextId * 10, label: normalizeTitle(action.label), done: false }],
              }
            : t
        ),
        nextId: state.nextId + 1,
      };
    }
    case 'TOGGLE_SUBTASK':
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId
            ? {
                ...t,
                subtasks: t.subtasks.map(s => (s.id === action.subtaskId ? { ...s, done: !s.done } : s)),
              }
            : t
        ),
      };
    case 'DELETE_SUBTASK':
      return {
        ...state,
        tasks: state.tasks.map(t =>
          t.id === action.taskId
            ? { ...t, subtasks: t.subtasks.filter(s => s.id !== action.subtaskId) }
            : t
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
