import { describe, expect, it } from "vitest";
import { repoError, repoValue } from "./project";

describe("repository field", () => {
  it("accepts owner/name and an empty field", () => {
    expect(repoError("acme/infra")).toBeNull();
    expect(repoError(" my-org/repo.name_2 ")).toBeNull();
    expect(repoError("")).toBeNull();
    expect(repoValue("  ")).toBeNull();
    expect(repoValue(" acme/infra ")).toBe("acme/infra");
  });

  it("rejects anything the API would refuse", () => {
    for (const bad of ["acme", "acme/infra/x", "https://github.com/acme/infra", "acme /infra", "acme/in fra"]) {
      expect(repoError(bad)).toMatch(/owner\/name/);
    }
    expect(repoError("a/" + "b".repeat(200))).toMatch(/200/);
  });
});
