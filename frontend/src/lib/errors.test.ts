import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { isNotFound } from "./errors";

describe("isNotFound", () => {
  it("is true for a 404 from the API", () => {
    expect(isNotFound(new ApiError(404, "not_found", "run not found"))).toBe(true);
  });

  it.each([new ApiError(500, "internal_error", "x"), new ApiError(0, "network_error", "x"), new Error("x"), null])(
    "is false otherwise (%#)", (err) => {
      expect(isNotFound(err)).toBe(false);
    });
});
