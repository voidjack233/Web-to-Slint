export function width(px: number) {
  return fetch(`/api/w?v=${px}`);
}
