import {useMemo, useState} from 'react';

export default function App() {
  const [items, setItems] = useState([
    {id:1, detail:{rank:2, label:'\uE000'}},
    {id:2, detail:{rank:1, label:'𐀀'}},
    {id:3, detail:{rank:2, label:'Zulu'}},
  ]);
  const [reverse, setReverse] = useState(false);
  const [visible, setVisible] = useState(true);
  const [needle, setNeedle] = useState(1);
  const [skip, setSkip] = useState(false);
  const [badges, setBadges] = useState(['amber', 'blue']);
  const [prefix, setPrefix] = useState('a');
  const sorted = useMemo(() => items.filter(row => visible && (!skip || row.id !== 2))
    .map((row, index) => ({id:row.id, index, detail:row.detail}))
    .toSorted((a, b) => reverse ? b.detail.rank - a.detail.rank : a.detail.rank - b.detail.rank),
    [items, visible, reverse, skip]);
  const copied = [...items].sort((a, b) =>
    a.detail.label < b.detail.label ? -1 : a.detail.label > b.detail.label ? 1 : 0);
  const labels = items.map(row => row.detail.label).toSorted();
  const numbers = [2, 10, -1].toSorted();
  const match = useMemo(() => sorted.find(row => row.id === needle), [sorted, needle]);
  const index = sorted.findIndex((row, position) => row.id === needle && position === 1);
  const some = sorted.some(row => row.id === needle);
  const every = sorted.every(row => row.detail.rank === 2);
  const stats = sorted.reduce((acc, row) => ({
    sum:acc.sum + row.detail.rank, count:acc.count + 1,
  }), {sum:0, count:0});
  const first = items.find(row => row.id);
  const hasLowRank = sorted.some(row => row.detail.rank === 1);
  const selected = copied.filter(row => !hasLowRank || row.detail.rank === 1)
    .map(row => ({id:row.id, label:row.detail.label}));
  const badgeList = badges.filter(label => label.startsWith(prefix)).map(label => ({label}));

  return <main>
    <button onClick={() => setReverse(!reverse)}>Reverse</button>
    <button onClick={() => setNeedle(3)}>Needle 3</button>
    <button onClick={() => setVisible(!visible)}>Toggle rows</button>
    <button onClick={() => setSkip(true)}>Skip middle</button>
    <button onClick={() => setPrefix('b')}>Badge filter</button>
    <button onClick={() => setBadges(prev => [...prev, 'berry'])}>Append badge</button>
    <button onClick={() => setItems(prev => [...prev, {id:4, detail:{rank:2, label:'Delta'}}])}>Append</button>
    <button onClick={() => setItems(prev => [...prev, {id:9, detail:{rank:2147483647, label:'Overflow row'}}])}>Overflow</button>
    <button>Match {match?.id ?? -1}</button>
    <button>Index {index}</button>
    <button>{some ? 'Some yes' : 'Some no'}</button>
    <button>{every ? 'Every yes' : 'Every no'}</button>
    <button>Sum {stats.sum}</button>
    <button>First {first?.id ?? -1}</button>
    <button>Copies {copied.length}, {labels.length}, {numbers.length}, {selected.length}, {badgeList.length}</button>
    {sorted.map(row => <button key={row.id}>Row {row.id}</button>)}
    {sorted.length === 0 && <button>No rows</button>}
  </main>;
}
