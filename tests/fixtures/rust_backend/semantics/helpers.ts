export function readNestedMeta(ws) {
  return ws.meta.flags.active ? ws.meta.tag.trim() : 'off';
}

export function readNoteLabel(ws) {
  return ws.note === undefined ? 'UNDEF' : ws.note === null ? 'NULL' : (ws.note ?? '').trim();
}

export function readConditional(ws) {
  return (ws.useAlt ? ws.alt : ws.primary).trim();
}

export function formatSummary(ws) {
  const len = ws.text.length;
  const trimmed = ws.text.trim();
  const lowered = ws.text.toLowerCase();
  const replaced = ws.text.replaceAll('a', ws.rep);
  return `${len}|${trimmed}|${lowered}|${replaced}`;
}
