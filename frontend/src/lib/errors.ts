import { ApiError } from "../api/client";

/** A 404 for the thing the page shows: e.g. a run whose project was deleted. */
export function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}
