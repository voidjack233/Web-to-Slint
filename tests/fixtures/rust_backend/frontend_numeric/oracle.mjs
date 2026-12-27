const mix = (left, right) => left + right;
const halfSum = (left, right) => (left + right) / 2;
const choose = (value, enabled) => enabled ? value : 1;

const big = 2000000000;
let amount = 0;
let stats = { inner: { total: 0 }, optional: null };

function trace() {
  console.log([
    amount, stats.inner.total, stats.optional ?? "none",
    choose(stats.inner.total + amount, !!amount), halfSum(big, big), 1 / amount,
    Number.isNaN(amount), Number.isFinite(amount), Number.isInteger(amount),
    Number.isSafeInteger(amount), amount ? "yes" : "no",
    Number.isFinite(stats.optional), Number.isFinite(String(amount)),
  ].join("|"));
}

console.log([
  9007199254740993, 1.25e-7, Math.PI, Number.MIN_VALUE, Math.round(-0.5),
  1 / Math.sign(-0), Math.min(), Math.max(), Math.floor(2.75), Math.ceil(-2.75),
  Math.trunc(-2.75), Math.sqrt(2.25), Math.abs(-1.5), Math.pow(2, 0.5), 2 ** 0.5,
].join("|"));
trace();
for (let i = 0; i < 3; i++) {
  amount = mix(amount, 0.2);
  stats = { inner: { total: mix(stats.inner.total, 0.1) }, optional: 0.1 };
  trace();
}
amount = choose(stats.inner.total + amount, !!amount);
trace();
stats.optional = choose(stats.inner.total + amount, !!amount);
trace();
amount = 16777217;
stats.optional = amount;
trace();
amount = -0;
stats.optional = null;
trace();
amount = NaN;
trace();
amount = Infinity;
trace();
