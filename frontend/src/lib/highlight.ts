import type { HighlighterCore } from "shiki/core";

let highlighter: Promise<HighlighterCore> | undefined;

/** Loaded on first use, with only the HCL grammar and one theme (not every language Shiki ships). */
function load(): Promise<HighlighterCore> {
  highlighter ??= (async () => {
    const [{ createHighlighterCore }, { createJavaScriptRegexEngine }] = await Promise.all([
      import("shiki/core"),
      import("shiki/engine/javascript"),
    ]);
    return createHighlighterCore({
      themes: [import("shiki/themes/github-light.mjs")],
      langs: [import("shiki/langs/hcl.mjs")],
      engine: createJavaScriptRegexEngine(),
    });
  })();
  return highlighter;
}

/** HTML for a file. Shiki escapes the code (`<` becomes `&#x3C;`); see highlight.test.ts. */
export async function highlightFile(path: string, code: string): Promise<string> {
  const h = await load();
  const lang = path.endsWith(".tf") ? "hcl" : "text";
  return h.codeToHtml(code, { lang, theme: "github-light" });
}
