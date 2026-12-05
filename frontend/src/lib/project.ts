/** The project form's repository field. Mirrors ProjectCreate.github_repo in app/api/schemas.py. */
const REPO = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
export const MAX_REPO_CHARS = 200;

/** "" means no repository (allowed: the project can still generate, but not open a PR). */
export function repoError(text: string): string | null {
  const t = text.trim();
  if (t === "") return null;
  if (t.length > MAX_REPO_CHARS) return `At most ${MAX_REPO_CHARS} characters.`;
  if (!REPO.test(t)) return "Use owner/name, for example acme/infra.";
  return null;
}

export function repoValue(text: string): string | null {
  return text.trim() === "" ? null : text.trim();
}
