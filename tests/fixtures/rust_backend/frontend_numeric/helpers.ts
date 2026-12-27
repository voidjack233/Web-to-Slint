export function mix(left: number, right: number): number {
  const result = add(left, right);
  return result;
}

function add(left: number, right: number): number {
  return left + right;
}

export function halfSum(left: number, right: number): number {
  return (left + right) / 2;
}

export function choose(value: number, enabled: boolean): number {
  if (enabled) return value;
  return 1;
}

export function checkedSum(left: number, right: number): number {
  return left + right;
}
