export function title(v: string) {
  return fetch(`/api/title?v=${v}`);
}
