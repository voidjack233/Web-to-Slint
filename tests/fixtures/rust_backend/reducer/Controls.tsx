export function Controls({ onAddTask, onDispatch }) {
  return (
    <div>
      <button onClick={() => onAddTask('  Gamma  ', 'from-child')}>Child add</button>
      <button onClick={() => onAddTask('   ', null)}>Child blank</button>
      <button onClick={() => onDispatch({ type: 'add', amount: 3 })}>Child step +3</button>
      <button onClick={() => onDispatch({ type: 'reset', amount: 0 })}>Child step reset</button>
    </div>
  );
}
