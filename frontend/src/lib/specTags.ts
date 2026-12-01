/**
 * "You asked" vs "Assumed" for every value in a spec.
 *
 * The parser records the JSON pointers of the values the user stated
 * (InfraSpec.explicit, returned as run.explicit_paths). A value is "asked"
 * when its own pointer or any parent pointer is listed: "/databases/0" marks
 * every field of that database. Anything else was chosen by the model or a
 * default, and the user should check it.
 */

export type Tag = "asked" | "assumed";

export interface SpecField {
  pointer: string;
  label: string; // path inside the group, e.g. "autoscaling.min"
  value: string;
  tag: Tag;
}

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

export function tagFor(pointer: string, explicitPaths: readonly string[]): Tag {
  return isExplicit(pointer, explicitPaths) ? "asked" : "assumed";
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
                explicitPaths: readonly string[], out: SpecField[]): void {
  for (const [key, value] of Object.entries(obj)) {
    const p = `${pointer}/${pointerToken(key)}`;
    const label = prefix ? `${prefix}.${key}` : key;
    if (isPlainObject(value)) {
      leaves(value, p, label, explicitPaths, out);
    } else {
      out.push({ pointer: p, label, value: display(value), tag: tagFor(p, explicitPaths) });
    }
  }
}

/** Groups by component: project-level fields, network, then one group per list item. */
export function groupSpec(spec: Record<string, unknown>, explicitPaths: readonly string[]): SpecGroup[] {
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
        if (isPlainObject(item)) leaves(item, ip, "", explicitPaths, fields);
        else fields.push({ pointer: ip, label: String(i), value: display(item), tag: tagFor(ip, explicitPaths) });
        const name = isPlainObject(item) && typeof item.name === "string" ? item.name : String(i);
        groups.push({ title: `${title}: ${name}`, pointer: ip, fields });
      });
    } else if (isPlainObject(value)) {
      const fields: SpecField[] = [];
      leaves(value, p, "", explicitPaths, fields);
      groups.push({ title, pointer: p, fields });
    } else {
      project.fields.push({ pointer: p, label: key, value: display(value), tag: tagFor(p, explicitPaths) });
    }
  }
  return groups.filter((g) => g.fields.length > 0);
}
