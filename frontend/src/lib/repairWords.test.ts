import { describe, expect, it } from "vitest";
import { describePath, patchChange, patchSentence, stopReasonWords } from "./repairWords";

const SPEC = { buckets: [{ name: "uploads" }], databases: [{ name: "orders" }] };

describe("patchSentence", () => {
  it("says what a rule patch did, with the component's name", () => {
    expect(patchSentence("/buckets/0/encryption", true, SPEC)).toBe("Encryption turned on for bucket uploads");
    expect(patchSentence("/buckets/0/versioning", true, SPEC)).toBe("Versioning turned on for bucket uploads");
    expect(patchSentence("/buckets/0/public_read", false, SPEC)).toBe("Public access blocked for bucket uploads");
    expect(patchSentence("/databases/0/backup_days", 7, SPEC)).toBe("Backups set to 7 days for database orders");
    expect(patchSentence("/databases/0/deletion_protection", true, SPEC))
      .toBe("Deletion protection turned on for database orders");
  });

  it("falls back to field and value for a field without a phrase", () => {
    expect(patchSentence("/databases/0/storage_gb", 50, SPEC)).toBe("storage_gb set to 50 for database orders");
  });

  it("uses the index when the spec is missing or has no such item", () => {
    expect(patchSentence("/buckets/3/encryption", true, SPEC)).toBe("Encryption turned on for bucket #3");
    expect(describePath("/buckets/0/encryption", null).component).toBe("bucket #0");
  });
});

describe("patchChange", () => {
  it("shows field: from → to", () => {
    expect(patchChange("/buckets/0/encryption", false, true, SPEC)).toBe("encryption: false → true");
  });
});

describe("stopReasonWords", () => {
  it("maps each stop reason to plain words", () => {
    expect(stopReasonWords("cap")).toBe("attempt limit reached");
    expect(stopReasonWords("no_progress")).toBe("no progress");
    expect(stopReasonWords("no_patch")).toBe("nothing left to fix automatically");
    expect(stopReasonWords("cycle")).toBe("spec already tried");
  });

  it("keeps an unknown reason visible", () => {
    expect(stopReasonWords("budget")).toBe("budget");
    expect(stopReasonWords(undefined)).toBe("unknown reason");
  });
});
