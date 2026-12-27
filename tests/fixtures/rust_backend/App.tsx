import {useState, useMemo} from 'react';
import {label} from './label';
export default function App() {
  const [rows, setRows] = useState([
    {id:1, group:'a', details:{title:'Alpha'}},
    {id:2, group:'b', details:{title:'Beta'}},
  ]);
  const [query, setQuery] = useState('a');
  const [popup, setPopup] = useState(false);
  const shown = useMemo(() => rows.filter(row => row.group === query)
    .map(row => ({id:row.id, text:label(row.details.title), detail:{group:row.group}})), [rows, query]);
  return <main>
    <input aria-label="Filter group" value={query} onChange={event => setQuery(event.target.value)} />
    <button onClick={() => setQuery('a')}>Group A</button>
    <button onClick={() => setQuery('b')}>Group B</button>
    <button onClick={() => setQuery('z')}>Group Z</button>
    <button onClick={() => setRows(prev => [...prev, {id:3, group:'z', details:{title:'Zeta'}}])}>Add</button>
    <button onClick={() => setRows(prev => prev.map((row, index) => index === 0 ? {...row, details:{title:'Renamed'}} : row))}>Rename</button>
    <button onClick={() => {
      setRows(prev => [...prev, {id:4, group:query === 'z' ? 'a' : 'b', details:{title:'Another'}}]);
      setQuery('a');
    }}>Add and switch</button>
    <button onClick={() => setRows(prev => prev.filter((_, index) => index !== 0))}>Remove first</button>
    <button onClick={() => setPopup(!popup)}>Toggle</button>
    {popup && <p>Local view</p>}
    <button>Rows: {shown.length}</button>
    {shown.length === 0 && <button>Nothing found</button>}
    {shown.map(row => <button key={row.id}>{row.text}</button>)}
  </main>;
}
