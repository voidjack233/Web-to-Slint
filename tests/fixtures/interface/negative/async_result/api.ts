export async function loadTask(): Promise<string> {
  const res = await fetch("/api/task");
  return res.text();
}
