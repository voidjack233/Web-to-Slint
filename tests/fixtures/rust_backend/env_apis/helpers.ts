export interface ItemRecord {
  id: string;
  title: string;
  weight: number;
  note?: string;
  archivedAt: string | null;
}

export interface WorkspaceState {
  items: ItemRecord[];
  banner: string | null;
  counter: number;
  lastId: string;
  dateReport: string;
  radixReport: string;
  jsonReport: string;
}

export const STORAGE_KEY = "w2s_env_apis_workspace";

export function defaultWorkspace(): WorkspaceState {
  return {
    items: [],
    banner: null,
    counter: 0,
    lastId: "",
    dateReport: "",
    radixReport: "",
    jsonReport: "",
  };
}

export function loadInitialWorkspace(): WorkspaceState {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw) {
      return JSON.parse(raw) as WorkspaceState;
    }
  } catch {
    // Corrupted or incompatible storage falls back cleanly.
  }
  return defaultWorkspace();
}

export function generateId(prefix: string): string {
  const ts = Date.now().toString(36);
  const rand = Math.random().toString(36).slice(2, 8);
  return `${prefix}_${ts}_${rand}`;
}

export function addDaysUtc(iso: string, days: number): string {
  const d = new Date(iso);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString();
}

export function formatLocalYmd(date: Date): string {
  const y = String(date.getFullYear());
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

export function tryIsoString(ms: number): string {
  try {
    return new Date(ms).toISOString();
  } catch {
    return "INVALID_ISO";
  }
}

export function runDateProbes(): string {
  const leap = new Date(Date.UTC(2024, 1, 29)).toISOString();
  const nonLeap = new Date(Date.UTC(2023, 1, 29)).toISOString();
  const y99 = new Date(Date.UTC(99, 0, 1)).toISOString();
  const neg = new Date(Date.UTC(-1, 0, 1)).toISOString();
  const maxClip = tryIsoString(8640000000000000);
  const minClip = tryIsoString(-8640000000000000);
  const overClip = tryIsoString(8640000000000001);
  const mutated = addDaysUtc("2024-01-31T00:00:00.000Z", 1);
  const springGap = new Date(2024, 2, 10, 2, 30, 0, 0);
  const fallBack = new Date("2024-11-03T01:30:00");
  const winter = new Date(2024, 0, 15, 12, 0, 0, 0);
  const invalid = new Date("not-a-date");
  const invalidFlag = Number.isNaN(invalid.getTime()) ? "nan" : "ok";
  return [
    leap,
    nonLeap,
    y99,
    neg,
    maxClip,
    minClip,
    overClip,
    mutated,
    `${springGap.toISOString()}|${springGap.getHours()}:${springGap.getMinutes()}|${springGap.getTimezoneOffset()}`,
    `${fallBack.toISOString()}|${fallBack.getHours()}:${fallBack.getMinutes()}|${fallBack.getTimezoneOffset()}`,
    `${formatLocalYmd(winter)}|${winter.toDateString()}|${winter.toUTCString()}|${winter.getTimezoneOffset()}`,
    `${invalidFlag}|${invalid.toDateString()}|${invalid.toUTCString()}`,
  ].join(";");
}

export function runRadixProbes(): string {
  const a = (0.5).toString(36);
  const b = (0.123456789).toString(36);
  const c = (0.1).toString(16);
  const d = (-10.25).toString(16);
  const e = (1234567890123).toString(36);
  const f = (1e21).toString(36);
  return `${a}|${b}|${c}|${d}|${e}|${f}`;
}

export interface JsonProbePayload {
  name: string;
  count: number;
  opt?: string;
  nullable: string | null;
  tri: string | null | undefined;
}

export function parseProbePayload(raw: string, fallback: JsonProbePayload): JsonProbePayload {
  try {
    return JSON.parse(raw) as JsonProbePayload;
  } catch {
    return fallback;
  }
}

export function parseProbeOrFallback(raw: string, fallback: JsonProbePayload): string {
  const parsed = parseProbePayload(raw, fallback);
  if (parsed.name === "__ERR__") {
    return "ERR";
  }
  const optTag = parsed.opt === undefined ? "UNDEF" : parsed.opt;
  const nullTag = parsed.nullable === null ? "NULL" : parsed.nullable;
  const triTag = parsed.tri === undefined ? "UNDEF" : parsed.tri === null ? "NULL" : parsed.tri;
  return `OK:${parsed.name}:${parsed.count}:${optTag}:${nullTag}:${triTag}`;
}

export function makeJsonProbeSample(mode: number): JsonProbePayload {
  if (mode === 0) {
    return {
      name: "alpha",
      count: NaN,
      opt: undefined,
      nullable: null,
      tri: undefined,
    };
  }
  if (mode === 1) {
    return {
      name: "beta",
      count: 3.5,
      opt: "present",
      nullable: "val",
      tri: null,
    };
  }
  return {
    name: "__ERR__",
    count: -1,
    opt: "ok",
    nullable: "ok",
    tri: "ok",
  };
}

export function runJsonProbes(mode: number): string {
  const sample = makeJsonProbeSample(mode);
  const sample2 = makeJsonProbeSample(mode + 1);
  const errSentinel = makeJsonProbeSample(mode + 2);
  const s1 = JSON.stringify(sample);
  const s2 = JSON.stringify(sample2);
  const pOk = parseProbeOrFallback('{"name":"ok","count":42,"nullable":null}', errSentinel);
  const pTriNull = parseProbeOrFallback('{"name":"ok","count":1,"nullable":"a","tri":null}', errSentinel);
  const pMalformed = parseProbeOrFallback("{broken", errSentinel);
  const pMissingReq = parseProbeOrFallback('{"count":1,"nullable":null}', errSentinel);
  const pMissingNullable = parseProbeOrFallback('{"name":"x","count":1}', errSentinel);
  const pWrongType = parseProbeOrFallback('{"name":"x","count":"notnum","nullable":null}', errSentinel);
  const pNullIntoOpt = parseProbeOrFallback('{"name":"x","count":1,"opt":null,"nullable":null}', errSentinel);
  return [s1, s2, pOk, pTriNull, pMalformed, pMissingReq, pMissingNullable, pWrongType, pNullIntoOpt].join(";");
}
