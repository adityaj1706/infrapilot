import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { RunFiles } from "../api/client";
import { highlightFile } from "../lib/highlight";

type FileOut = RunFiles["files"][number];

function Viewer({ file }: { file: FileOut }) {
  // Keyed by content hash: a file is highlighted once and then cached.
  const html = useQuery({
    queryKey: ["highlight", file.path, file.sha256],
    queryFn: () => highlightFile(file.path, file.content),
    staleTime: Infinity,
  });
  if (!html.data) {
    // Plain React text until the highlighter has loaded (or if it failed).
    return <pre className="overflow-auto p-3 font-mono text-xs leading-5">{file.content}</pre>;
  }
  return (
    <div
      className="overflow-auto text-xs leading-5 [&_pre]:p-3"
      // The one place raw HTML is allowed (eslint no-restricted-syntax): Shiki escapes
      // the code it highlights (`<` -> `&#x3C;`, tested in highlight.test.ts), and the
      // markup around it is Shiki's own spans, so file content cannot inject HTML.
      // eslint-disable-next-line no-restricted-syntax
      dangerouslySetInnerHTML={{ __html: html.data }}
    />
  );
}

export function FilesView({ files }: { files: RunFiles | undefined }) {
  const [selected, setSelected] = useState<string | null>(null);
  if (!files || files.files.length === 0) {
    return <p className="text-sm text-slate-500">No files yet: they appear after GENERATING.</p>;
  }
  const current = files.files.find((f) => f.path === selected) ?? files.files[0]!;
  return (
    <div className="flex min-h-96 gap-3">
      <ul className="w-44 shrink-0 space-y-0.5 text-sm">
        <li className="mb-1 text-xs text-slate-500">Attempt {files.attempt}</li>
        {files.files.map((f) => (
          <li key={f.path}>
            <button
              type="button"
              onClick={() => setSelected(f.path)}
              className={`w-full truncate rounded px-2 py-1 text-left font-mono text-xs ${f.path === current.path ? "bg-slate-800 text-white" : "hover:bg-slate-200"}`}
            >
              {f.path}
            </button>
          </li>
        ))}
      </ul>
      <div className="min-w-0 flex-1 rounded border border-slate-200 bg-white">
        <div className="border-b border-slate-200 px-3 py-1.5 font-mono text-xs text-slate-600">{current.path}</div>
        <Viewer key={current.path} file={current} />
      </div>
    </div>
  );
}
