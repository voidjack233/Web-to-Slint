export type ScoreBox = { score: number };

export function scalePair(a: number, b: number): number {
  return (a + b) / 2;
}

export function checkedBump(n: number, delta: number): number {
  return n + delta;
}

export function weightedScore(score: number, bonus: number | null, factor: number): number {
  const b = bonus ?? 0;
  const adjusted = b + Math.sign(score) * 0.5;
  const mag = Math.sqrt(Math.max(0, Math.abs(factor))) + Math.pow(2, 2) * 0;
  return Math.round(Math.trunc(adjusted * 4) / 4 + b ** 2 + mag * 0.25);
}

export function pickBetterScoreIsZero(useFirst: boolean, a: ScoreBox, b: ScoreBox): boolean {
  return (useFirst ? a : b).score === 0;
}

export function classifyNumber(x: number): string {
  const flags =
    (Number.isNaN(x) ? 'N' : '') +
    (Number.isFinite(x) ? 'F' : '') +
    (Number.isInteger(x) ? 'I' : '') +
    (Number.isSafeInteger(x) ? 'S' : '') +
    (x ? 'T' : 'f');
  return flags;
}
