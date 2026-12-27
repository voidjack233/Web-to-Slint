import {
  WorkspaceState,
  generateId,
  runDateProbes,
  runJsonProbes,
  runRadixProbes,
} from "./helpers";

export type Action =
  | { type: "ADD_ITEM"; title: string; weight: number; note?: string; archivedAt: string | null }
  | { type: "SET_BANNER"; text: string }
  | { type: "CLEAR_BANNER" }
  | { type: "BUMP_COUNTER" }
  | { type: "RUN_PROBES" };

export function workspaceReducer(state: WorkspaceState, action: Action): WorkspaceState {
  switch (action.type) {
    case "ADD_ITEM": {
      const id = generateId("tsk");
      return {
        ...state,
        lastId: id,
        banner: `Added ${action.title}`,
        items: [
          ...state.items,
          {
            id,
            title: action.title,
            weight: action.weight,
            note: action.note,
            archivedAt: action.archivedAt,
          },
        ],
      };
    }
    case "SET_BANNER":
      return { ...state, banner: action.text };
    case "CLEAR_BANNER":
      return { ...state, banner: null };
    case "BUMP_COUNTER":
      return { ...state, counter: state.counter + 1 };
    case "RUN_PROBES":
      return {
        ...state,
        dateReport: runDateProbes(),
        radixReport: runRadixProbes(),
        jsonReport: runJsonProbes(state.counter),
      };
    default:
      return state;
  }
}
