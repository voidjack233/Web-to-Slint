export function readDraft(): string {
  return localStorage.getItem("draft") || "";
}
