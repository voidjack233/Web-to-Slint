import { title } from "./api";

export function App(props: { title: string }) {
  return (
    <div>
      <span>{props.title}</span>
      <button onClick={() => title(props.title)}>Update</button>
    </div>
  );
}
