/**
 * "Changed by repair", "You asked" or "Assumed" for every value in a spec.
 *
 * The parser records the JSON pointers of the values the user stated
 * (InfraSpec.explicit, returned as run.explicit_paths). A value is "asked"
 * when its own pointer or any parent pointer is listed: "/databases/0" marks
 * every field of that database. Anything else was chosen by the model or a
 * default, and the user should check it.
 *
 * A value a repair patch changed is "repaired", which wins over both. The
 * requirement lock forbids repairing an asked value, so a field that is both
 * is a bug somewhere: it keeps the "repaired" tag and sets `conflict`, so the
 * page shows a warning instead of hiding either fact.
 */
import type { components } from "../api/schema";

export type Tag = "repaired" | "asked" | "assumed";
type AppliedPatch = components["schemas"]["AppliedPatch"];

export interface RepairInfo {
  from: unknown; // the value before the first repair of this field
  to: unknown; // the value after the last one
  finding: string | null; // the check behind the last repair
  attempt: number;
}

export interface SpecField {
  pointer: string;
  label: string; // path inside the group, e.g. "autoscaling.min"
  value: string;
  tag: Tag;
  repair: RepairInfo | null;
  conflict: boolean; // repaired AND asked: should be impossible
}

export type Repairs = ReadonlyMap<string, RepairInfo>;

/** Applied patches by path; a field patched twice keeps the first `from` and the last `to`. */
export function repairsByPath(patches: readonly AppliedPatch[]): Repairs {
  const out = new Map<string, RepairInfo>();
  for (const p of patches) {
    const prev = out.get(p.path);
    out.set(p.path, { from: prev ? prev.from : p.from_value, to: p.to_value, finding: p.finding, attempt: p.attempt });
  }
  return out;
}

const NO_REPAIRS: Repairs = new Map();

export interface SpecGroup {
  title: string;
  pointer: string;
  fields: SpecField[];
}

/** Top-level keys that are metadata about the spec, not infrastructure. */
const NOT_FIELDS = new Set(["version", "explicit", "assumptions", "unsupported"]);
const GROUP_TITLES: Record<string, string> = {
  network: "Network",
  services: "Service",
  databases: "Database",
  buckets: "Bucket",
  grants: "Grant",
};

/** RFC 6901: "~" -> "~0", "/" -> "~1". */
export function pointerToken(key: string | number): string {
  return String(key).replace(/~/g, "~0").replace(/\//g, "~1");
}

export function isExplicit(pointer: string, explicitPaths: readonly string[]): boolean {
  // The "/" suffix stops "/buckets/1" from matching "/buckets/10".
  return explicitPaths.some((p) => pointer === p || pointer.startsWith(p + "/"));
}

export function tagFor(pointer: string, explicitPaths: readonly string[], repairs: Repairs = NO_REPAIRS): Tag {
  if (repairs.has(pointer)) return "repaired";
  return isExplicit(pointer, explicitPaths) ? "asked" : "assumed";
}

function field(pointer: string, label: string, value: string, explicitPaths: readonly string[],
               repairs: Repairs): SpecField {
  const repair = repairs.get(pointer) ?? null;
  return {
    pointer, label, value, repair,
    tag: tagFor(pointer, explicitPaths, repairs),
    conflict: repair !== null && isExplicit(pointer, explicitPaths),
  };
}

function display(value: unknown): string {
  if (typeof value === "string") return value;
  if (value === null || typeof value !== "object") return String(value);
  return JSON.stringify(value);
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

/** Leaf values of an object, flattened: {autoscaling: {min: 1}} -> "autoscaling.min". */
function leaves(obj: Record<string, unknown>, pointer: string, prefix: string,
                explicitPaths: readonly string[], repairs: Repairs, out: SpecField[]): void {
  for (const [key, value] of Object.entries(obj)) {
    const p = `${pointer}/${pointerToken(key)}`;
    const label = prefix ? `${prefix}.${key}` : key;
    if (isPlainObject(value)) {
      leaves(value, p, label, explicitPaths, repairs, out);
    } else {
      out.push(field(p, label, display(value), explicitPaths, repairs));
    }
  }
}

/** Groups by component: project-level fields, network, then one group per list item. */
export function groupSpec(spec: Record<string, unknown>, explicitPaths: readonly string[],
                          repairs: Repairs = NO_REPAIRS): SpecGroup[] {
  const project: SpecGroup = { title: "Project", pointer: "", fields: [] };
  const groups: SpecGroup[] = [project];
  for (const [key, value] of Object.entries(spec)) {
    if (NOT_FIELDS.has(key)) continue;
    const p = `/${pointerToken(key)}`;
    const title = GROUP_TITLES[key] ?? key;
    if (Array.isArray(value)) {
      value.forEach((item, i) => {
        const ip = `${p}/${i}`;
        const fields: SpecField[] = [];
        if (isPlainObject(item)) leaves(item, ip, "", explicitPaths, repairs, fields);
        else fields.push(field(ip, String(i), display(item), explicitPaths, repairs));
        const name = isPlainObject(item) && typeof item.name === "string" ? item.name : String(i);
        groups.push({ title: `${title}: ${name}`, pointer: ip, fields });
      });
    } else if (isPlainObject(value)) {
      const fields: SpecField[] = [];
      leaves(value, p, "", explicitPaths, repairs, fields);
      groups.push({ title, pointer: p, fields });
    } else {
      project.fields.push(field(p, key, display(value), explicitPaths, repairs));
    }
  }
  return groups.filter((g) => g.fields.length > 0);
}
