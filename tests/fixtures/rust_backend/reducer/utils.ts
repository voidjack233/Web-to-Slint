export const MAX_TITLE_LEN = 32;

export function normalizeTitle(raw) {
  return raw.trim();
}

export function isValidTitle(raw) {
  const cleaned = normalizeTitle(raw);
  return cleaned.length > 0 && cleaned.length <= MAX_TITLE_LEN;
}

export function summarizeTasks(tasks) {
  const total = tasks.length;
  const open = tasks.filter(t => !t.done).length;
  return `${open}/${total}`;
}
