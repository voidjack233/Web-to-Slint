let rows = [
  {id: 1, group: 'a', details: {title: 'Alpha'}},
  {id: 2, group: 'b', details: {title: 'Beta'}},
];
let query = 'a';
const print = () => {
  const result = rows.filter(row => row.group === query).map(row => ({
    id: row.id, text: row.details.title === 'Alpha' ? 'A' : row.details.title, detail: {group: row.group},
  }));
  console.log([result.length, result.length === 0, ...result.map(row => `${row.id}:${row.text}:${row.detail.group}`)].join('|'));
};
print(); // attach
print(); // independent UI state
query = 'b';
print();
print(); // same criterion
query = 'z';
print();
rows = [...rows, {id: 3, group: 'z', details: {title: 'Zeta'}}];
print();
rows = [...rows, {id: 4, group: query === 'z' ? 'a' : 'b', details: {title: 'Another'}}];
query = 'a';
print();
rows = rows.map((row, index) => index === 0 ? {...row, details: {title: 'Renamed'}} : row);
print();
query = 'b';
print();
query = 'a';
print();
rows = rows.filter((_, index) => index !== 0);
print();
