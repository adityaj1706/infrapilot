import { describe, expect, it } from "vitest";
import { groupSpec, isExplicit, pointerToken, repairsByPath, tagFor } from "./specTags";

const SPEC = {
  version: 1,
  name: "shop",
  region: "us-east-1",
  environment: "dev",
  network: { nat_gateway: "none" },
  services: [{ name: "api", port: 3000, autoscaling: { min: 1, max: 5, target_cpu: 60 } }],
  databases: [{ name: "orders", engine: "postgres", backup_days: 0, deletion_protection: false }],
  buckets: Array.from({ length: 11 }, (_, i) => ({ name: `b${i}`, encryption: true })),
  grants: [],
  explicit: ["/databases/0/backup_days"],
  assumptions: ["region defaults to us-east-1"],
  unsupported: [{ request: "a CDN", reason: "not supported" }],
};

function tagOf(groups: ReturnType<typeof groupSpec>, pointer: string) {
  const field = groups.flatMap((g) => g.fields).find((f) => f.pointer === pointer);
  if (!field) throw new Error(`no field ${pointer}`);
  return field.tag;
}

describe("isExplicit / tagFor", () => {
  it("tags the exact pointer as asked", () => {
    expect(tagFor("/databases/0/backup_days", ["/databases/0/backup_days"])).toBe("asked");
  });

  it("tags a child of a listed parent pointer as asked", () => {
    expect(isExplicit("/databases/0/engine", ["/databases/0"])).toBe(true);
    expect(isExplicit("/services/0/autoscaling/max", ["/services/0/autoscaling"])).toBe(true);
    expect(isExplicit("/buckets/3/name", ["/buckets"])).toBe(true);
  });

  it("does not treat a sibling with a longer index or name as a child", () => {
    expect(isExplicit("/buckets/10/name", ["/buckets/1"])).toBe(false);
    expect(isExplicit("/databases/0/backup_days_extra", ["/databases/0/backup_days"])).toBe(false);
  });

  it("never tags a parent as asked because a child was", () => {
    expect(isExplicit("/databases/0", ["/databases/0/backup_days"])).toBe(false);
  });

  it("tags everything assumed when explicit_paths is empty", () => {
    expect(tagFor("/region", [])).toBe("assumed");
  });

  it("escapes pointer tokens per RFC 6901", () => {
    expect(pointerToken("a/b~c")).toBe("a~1b~0c");
  });
});

describe("groupSpec", () => {
  it("groups fields by component and leaves out metadata", () => {
    const groups = groupSpec(SPEC, []);
    expect(groups.map((g) => g.title)).toEqual([
      "Project", "Network", "Service: api", "Database: orders",
      ...Array.from({ length: 11 }, (_, i) => `Bucket: b${i}`),
    ]);
    const labels = groups.flatMap((g) => g.fields.map((f) => f.label));
    for (const meta of ["version", "explicit", "assumptions", "unsupported"]) {
      expect(labels).not.toContain(meta);
    }
    expect(groups[2]!.fields.map((f) => f.label)).toContain("autoscaling.min");
  });

  it("tags only the stated value when one leaf pointer is explicit", () => {
    const groups = groupSpec(SPEC, SPEC.explicit);
    expect(tagOf(groups, "/databases/0/backup_days")).toBe("asked");
    expect(tagOf(groups, "/databases/0/deletion_protection")).toBe("assumed");
    expect(tagOf(groups, "/region")).toBe("assumed");
  });

  it("tags all fields of a component, nested ones too, when its pointer is explicit", () => {
    const groups = groupSpec(SPEC, ["/services/0", "/buckets/1"]);
    expect(tagOf(groups, "/services/0/autoscaling/max")).toBe("asked");
    expect(tagOf(groups, "/services/0/port")).toBe("asked");
    expect(tagOf(groups, "/buckets/1/encryption")).toBe("asked");
    expect(tagOf(groups, "/buckets/10/encryption")).toBe("assumed");
  });

  it("shows boolean and number values as text", () => {
    const db = groupSpec(SPEC, []).find((g) => g.title === "Database: orders")!;
    expect(db.fields.find((f) => f.label === "deletion_protection")!.value).toBe("false");
    expect(db.fields.find((f) => f.label === "backup_days")!.value).toBe("0");
  });
});

const patch = (path: string, from_value: unknown, to_value: unknown, attempt = 1, finding = "CKV_AWS_19") =>
  ({ attempt, path, from_value, to_value, by: "rule" as const, finding });

describe("Changed by repair", () => {
  const spec = { name: "x", buckets: [{ name: "uploads", encryption: true, versioning: true }] };
  const field = (groups: ReturnType<typeof groupSpec>, pointer: string) =>
    groups.flatMap((g) => g.fields).find((f) => f.pointer === pointer)!;

  it("tags a repaired field with its old value, new value and finding", () => {
    const groups = groupSpec(spec, [], repairsByPath([patch("/buckets/0/encryption", false, true)]));
    const f = field(groups, "/buckets/0/encryption");
    expect(f.tag).toBe("repaired");
    expect(f.repair).toEqual({ from: false, to: true, finding: "CKV_AWS_19", attempt: 1 });
    expect(f.conflict).toBe(false);
    expect(field(groups, "/buckets/0/versioning").tag).toBe("assumed");
  });

  it("ranks repaired over asked over assumed", () => {
    const repairs = repairsByPath([patch("/a", 1, 2)]);
    expect(tagFor("/a", ["/a"], repairs)).toBe("repaired");
    expect(tagFor("/b", ["/b"], repairs)).toBe("asked");
    expect(tagFor("/c", [], repairs)).toBe("assumed");
  });

  it("flags a field that is both asked and repaired instead of hiding either", () => {
    const groups = groupSpec(spec, ["/buckets/0"], repairsByPath([patch("/buckets/0/encryption", false, true)]));
    const f = field(groups, "/buckets/0/encryption");
    expect(f.tag).toBe("repaired");
    expect(f.conflict).toBe(true);
    // failing input: an asked field nobody repaired has no conflict
    expect(field(groups, "/buckets/0/versioning")).toMatchObject({ tag: "asked", conflict: false });
  });

  it("keeps the first from and the last to when a field was repaired twice", () => {
    const r = repairsByPath([patch("/x", 0, 1, 1, "A"), patch("/x", 1, 7, 2, "B")]).get("/x");
    expect(r).toEqual({ from: 0, to: 7, finding: "B", attempt: 2 });
  });
});
