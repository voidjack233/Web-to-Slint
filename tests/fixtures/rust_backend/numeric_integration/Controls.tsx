export function Controls({
  label,
  step,
  onTrigger,
}: {
  label: string;
  step: number;
  onTrigger: (delta: number) => void;
}) {
  return <button onClick={() => onTrigger(step)}>{label}</button>;
}
