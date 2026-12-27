let items = [
  {id:1, detail:{rank:2, label:'\uE000'}},
  {id:2, detail:{rank:1, label:'𐀀'}},
  {id:3, detail:{rank:2, label:'Zulu'}},
];
let reverse = false;
let visible = true;
let needle = 1;
let skip = false;
let badges = ['amber', 'blue'];
let prefix = 'a';

function print() {
  const sorted = items.filter(row => visible && (!skip || row.id !== 2))
    .map((row, index) => ({id:row.id, index, detail:row.detail}))
    .toSorted((a, b) => reverse ? b.detail.rank - a.detail.rank : a.detail.rank - b.detail.rank);
  const copied = [...items].sort((a, b) =>
    a.detail.label < b.detail.label ? -1 : a.detail.label > b.detail.label ? 1 : 0);
  const labels = items.map(row => row.detail.label).toSorted();
  const numbers = [2, 10, -1].toSorted();
  const match = sorted.find(row => row.id === needle);
  const index = sorted.findIndex((row, position) => row.id === needle && position === 1);
  const some = sorted.some(row => row.id === needle);
  const every = sorted.every(row => row.detail.rank === 2);
  const stats = sorted.reduce((acc, row) => ({
    sum:acc.sum + row.detail.rank, count:acc.count + 1,
  }), {sum:0, count:0});
  const hasLowRank = sorted.some(row => row.detail.rank === 1);
  const selected = copied.filter(row => !hasLowRank || row.detail.rank === 1)
    .map(row => ({id:row.id, label:row.detail.label}));
  const badgeList = badges.filter(label => label.startsWith(prefix)).map(label => ({label}));

  console.log([
    sorted.map(row => `${row.id}:${row.index}`).join(','),
    copied.map(row => row.id).join(','), labels.join(','), numbers.join(','),
    match?.id ?? -1, index, some, every, stats.sum, stats.count, items.find(row => row.id)?.id ?? -1,
    selected.map(row => row.id).join(','), badgeList.map(row => row.label).join(','),
  ].join('|'));
}

print();
reverse = true;
print();
needle = 3;
print();
prefix = 'b';
print();
badges = [...badges, 'berry'];
print();
visible = false;
print();
visible = true;
print();
// Rust rejects the deliberately overflowing transaction before publishing.
print();
items = [...items, {id:4, detail:{rank:2, label:'Delta'}}];
print();
skip = true;
print();
