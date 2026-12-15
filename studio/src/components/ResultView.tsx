import type { ToolResult } from "../api";
import { JsonView } from "./ui";

function pretty(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

export function ResultView({ result }: { result: ToolResult }) {
  const blocks = result.content ?? [];
  return (
    <div className={`result ${result.isError ? "result-error" : ""}`}>
      {blocks.length === 0 && <JsonView value={result} />}
      {blocks.map((block, i) => {
        if (block.type === "image" && block.data) {
          return <img key={i} className="result-image" alt="ツールが返した画像" src={`data:${block.mimeType ?? "image/jpeg"};base64,${block.data}`} />;
        }
        if (block.type === "text" && block.text !== undefined) {
          return <JsonView key={i} value={pretty(block.text)} />;
        }
        return <JsonView key={i} value={block} />;
      })}
    </div>
  );
}
