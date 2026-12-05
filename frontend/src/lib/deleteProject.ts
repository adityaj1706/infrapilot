/** The delete-project dialog (Task 19). Pure, so the confirm rule is unit-tested. */
import { ApiError } from "../api/client";

export const DELETE_WARNING =
  "This permanently deletes the project and all its runs. Pull requests already opened on GitHub are not affected.";

/** "Delete" is enabled only once the user has typed the project's name. Surrounding
 * spaces are ignored on both sides (a trailing space in a name is invisible). */
export function canConfirmDelete(typed: string, projectName: string): boolean {
  const want = projectName.trim();
  return want !== "" && typed.trim() === want;
}

/** The active runs named by a 409 project_busy, or null for any other error. */
export function busyRunIds(error: unknown): string[] | null {
  if (!(error instanceof ApiError) || error.status !== 409 || error.code !== "project_busy") return null;
  const ids = error.details.active_run_ids;
  return Array.isArray(ids) ? ids.filter((x): x is string => typeof x === "string") : [];
}
