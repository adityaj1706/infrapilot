import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { busyRunIds, canConfirmDelete } from "./deleteProject";

describe("canConfirmDelete", () => {
  it.each([
    ["shop", "shop", true],
    ["  shop ", "shop", true],
    ["shop", "shop ", true],
    ["", "shop", false],
    ["Shop", "shop", false], // case matters: the name must be typed as shown
    ["sho", "shop", false],
    ["shop!", "shop", false],
    ["   ", "   ", false], // never enabled by an empty match
  ])("typed %j for %j -> %s", (typed, name, ok) => {
    expect(canConfirmDelete(typed, name)).toBe(ok);
  });
});

describe("busyRunIds", () => {
  it("lists the active runs of a 409 project_busy", () => {
    const err = new ApiError(409, "project_busy", "busy", { active_run_ids: ["a", 7, "b"] });
    expect(busyRunIds(err)).toEqual(["a", "b"]);
  });

  it("is an empty list when the details are missing", () => {
    expect(busyRunIds(new ApiError(409, "project_busy", "busy"))).toEqual([]);
  });

  it.each([
    new ApiError(404, "not_found", "gone"),
    new ApiError(409, "run_active", "x", { active_run_ids: ["a"] }),
    new Error("network"),
    null,
  ])("is null for other errors (%#)", (err) => {
    expect(busyRunIds(err)).toBeNull();
  });
});
