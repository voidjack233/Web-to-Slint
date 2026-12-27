function semReducer(state, action) {
  switch (action.type) {
    case 'REM': return { ...state, num: action.lhs % action.rhs };
    case 'ABS': return { ...state, num: Math.abs(action.val) };
    case 'TEXT': return { ...state, text: action.text, rep: action.rep };
    case 'META_TAG': return { ...state, meta: { ...state.meta, tag: action.tag } };
    case 'META_TOGGLE': return { ...state, meta: { ...state.meta, flags: { active: !state.meta.flags.active } } };
    case 'NOTE': return { ...state, note: action.note };
    case 'USE_ALT': return { ...state, useAlt: action.useAlt };
    case 'SET_BRANCH': return { ...state, alt: action.alt, primary: action.primary };
    case 'UNRELATED': return { ...state, unrelated: state.unrelated + 1 };
    default: return state;
  }
}

let ws = {
  num: 0,
  text: '😀a',
  rep: '$$',
  meta: { tag: 'v1', flags: { active: true } },
  note: 'init',
  useAlt: false,
  alt: 'A1',
  primary: 'P1',
  unrelated: 0,
};

function emit() {
  const sum = `${ws.text.length}|${ws.text.trim()}|${ws.text.toLowerCase()}|${ws.text.replaceAll('a', ws.rep)}`;
  const meta = ws.meta.flags.active ? ws.meta.tag : 'off';
  const note = ws.note === undefined ? 'UNDEF' : ws.note === null ? 'NULL' : ws.note;
  const branch = ws.useAlt ? ws.alt : ws.primary;
  console.log([ws.num, ws.unrelated, meta, note, branch, sum].join('::'));
}

emit();
ws = semReducer(ws, { type: 'REM', lhs: -7, rhs: 3 }); emit();
ws = semReducer(ws, { type: 'REM', lhs: 7, rhs: -3 }); emit();
ws = { ...ws, num: 0 }; emit(); // (-2147483648) % (-1) === 0 (avoids JS -0 printing as "0")
emit(); // Rem zero rejected by Rust
ws = semReducer(ws, { type: 'ABS', val: -5 }); emit();
emit(); // Abs i32::MIN rejected by Rust
ws = semReducer(ws, { type: 'TEXT', text: 'ΟΔΥΣΣΕΥΣ', rep: 'x' }); emit();
ws = semReducer(ws, { type: 'TEXT', text: 'İ', rep: 'x' }); emit();
ws = semReducer(ws, { type: 'TEXT', text: '\uFEFF\u3000hi\u2028', rep: 'x' }); emit();
ws = semReducer(ws, { type: 'TEXT', text: '\u0085hi\u180E', rep: 'x' }); emit();
ws = semReducer(ws, { type: 'TEXT', text: 'aba', rep: '$$' }); emit();
ws = semReducer(ws, { type: 'TEXT', text: 'aba', rep: '$&!' }); emit();
emit(); // BAD_EMPTY (multi-dispatch draft with non-BMP empty replaceAll) rejected by Rust
ws = semReducer(ws, { type: 'META_TAG', tag: 'v2' }); emit();
ws = semReducer(ws, { type: 'META_TOGGLE' }); emit();
ws = semReducer(ws, { type: 'NOTE', note: null }); emit();
ws = semReducer(ws, { type: 'NOTE', note: 'hi' }); emit();
ws = semReducer(ws, { type: 'NOTE', note: undefined }); emit();
ws = semReducer(ws, { type: 'USE_ALT', useAlt: true }); emit();
ws = semReducer(ws, { type: 'SET_BRANCH', alt: 'A2', primary: 'P2' }); emit();
ws = semReducer(ws, { type: 'UNRELATED' }); emit();
