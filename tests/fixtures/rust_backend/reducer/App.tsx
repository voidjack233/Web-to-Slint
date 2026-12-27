import { useMemo, useReducer, useState } from 'react';
import { Controls } from './Controls';
import { createInitialWorkspace, workspaceReducer } from './reducer';
import { summarizeTasks } from './utils';

function stepReducer(state, action) {
  switch (action.type) {
    case 'add':
      return { step: state.step + action.amount };
    case 'reset':
      return { step: 0 };
    default:
      return state;
  }
}

export default function App() {
  const [ws, dispatch] = useReducer(workspaceReducer, 10, createInitialWorkspace);
  const [stepState, stepDispatch] = useReducer(stepReducer, { step: 2 });
  const [panelOpen, setPanelOpen] = useState(false);

  const visible = useMemo(
    () =>
      ws.tasks
        .filter(t => !ws.onlyOpen || !t.done)
        .map(t => ({ id: t.id, title: t.title, done: t.done, subCount: t.subtasks.length })),
    [ws.tasks, ws.onlyOpen]
  );

  const doneCount = useMemo(
    () => ws.tasks.reduce((acc, t) => acc + (t.done ? 1 : 0), 0),
    [ws.tasks]
  );

  const summary = summarizeTasks(ws.tasks);

  return (
    <main>
      <button onClick={() => { dispatch({ type: 'INC' }); dispatch({ type: 'INC' }); }}>Inc twice</button>
      <button onClick={() => {
        dispatch({ type: 'ADD_COUNT', amount: ws.count });
        dispatch({ type: 'INC' });
      }}>Double snap</button>
      <button onClick={() => dispatch({ type: 'ADD', title: 'Delta', note: null })}>Add null note</button>
      <button onClick={() => dispatch({ type: 'ADD_SUBTASK', taskId: 1, label: 'Sub B' })}>Add sub</button>
      <button onClick={() => dispatch({ type: 'TOGGLE_SUBTASK', taskId: 1, subtaskId: 101 })}>Toggle sub</button>
      <button onClick={() => dispatch({ type: 'DELETE_SUBTASK', taskId: 1, subtaskId: 101 })}>Delete sub</button>
      <button onClick={() => dispatch({ type: 'SET_FILTER', onlyOpen: !ws.onlyOpen })}>Toggle filter</button>
      <button onClick={() => dispatch({ type: 'SET_NOTE', note: 'hi', lastNote: 'prev' })}>Set note</button>
      <button onClick={() => dispatch({ type: 'CLEAR_NOTE' })}>Clear note</button>
      <button onClick={() => dispatch({ type: 'UNKNOWN' })}>Unknown</button>
      <button onClick={() => {
        dispatch({ type: 'ADD', title: 'RollbackMe', note: 'dirty' });
        dispatch({ type: 'ADD_COUNT', amount: 2147483647 });
      }}>Overflow</button>
      <button onClick={() => dispatch({ type: 'RESET', seed: 5 })}>Reset</button>
      <button onClick={() => setPanelOpen(!panelOpen)}>Toggle panel</button>
      <Controls
        onAddTask={(title, note) => dispatch({ type: 'ADD', title, note })}
        onDispatch={stepDispatch}
      />
      {panelOpen && <p>Panel open</p>}
      <p>Count {ws.count}</p>
      <p>Step {stepState.step}</p>
      <p>Done {doneCount}</p>
      <p>Summary {summary}</p>
      <p>Note {ws.note ?? 'NONE'}</p>
      <p>Last {ws.lastNote === undefined ? 'UNDEF' : ws.lastNote === null ? 'NULL' : ws.lastNote}</p>
      {visible.map(row => (
        <div key={row.id}>
          <button onClick={() => dispatch({ type: 'TOGGLE', id: row.id })}>Toggle {row.id}</button>
          <button onClick={() => dispatch({ type: 'REMOVE', id: row.id })}>Remove {row.id}</button>
          <span>{row.title}:{row.done ? 'D' : 'O'}:{row.subCount}</span>
        </div>
      ))}
    </main>
  );
}
