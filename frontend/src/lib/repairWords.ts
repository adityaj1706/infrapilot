/**
 * Plain words for repair patches and stop reasons, shared by the timeline,
 * the Spec tab and the Findings tab.
 */

type Spec = Record<string, unknown> | null | undefined;

const KIND: Record<string, string> = { buckets: "bucket", databases: "database", services: "service" };

/** Mirrors STOP_WORDS in backend/app/findings/repair.py. */
const STOP_WORDS: Record<string, string> = {
  cap: "attempt limit reached",
  no_progress: "no progress",
  no_patch: "nothing left to fix automatically",
  cycle: "spec already tried",
};

export function stopReasonWords(reason: unknown): string {
  return typeof reason === "string" ? (STOP_WORDS[reason] ?? reason) : "unknown reason";
}

export function show(v: unknown): string {
  return v === undefined ? "?" : typeof v === "string" ? v : JSON.stringify(v);
}

/** "/buckets/0/encryption" -> { component: "bucket uploads", field: "encryption" }. */
export function describePath(path: string, spec: Spec): { component: string; field: string } {
  const [, list = "", index = "", ...rest] = path.split("/");
  const field = rest.join(".") || list;
  const kind = KIND[list];
  if (!kind) return { component: "the project", field };
  const items = spec?.[list];
  const item = Array.isArray(items) ? items[Number(index)] : undefined;
  const name = typeof item === "object" && item !== null && typeof (item as { name?: unknown }).name === "string"
    ? (item as { name: string }).name : `#${index}`;
  return { component: `${kind} ${name}`, field };
}

function onOff(v: unknown): string | null {
  return v === true ? "on" : v === false ? "off" : null;
}

/** "Encryption turned on for bucket uploads": the change a patch made, in words. */
export function patchSentence(path: string, to: unknown, spec: Spec): string {
  const { component, field } = describePath(path, spec);
  const toggle = onOff(to);
  switch (field) {
    case "encryption":
    case "versioning":
      if (toggle) return `${field[0]!.toUpperCase()}${field.slice(1)} turned ${toggle} for ${component}`;
      break;
    case "deletion_protection":
      if (toggle) return `Deletion protection turned ${toggle} for ${component}`;
      break;
    case "multi_az":
      if (toggle) return `Multi-AZ turned ${toggle} for ${component}`;
      break;
    case "public_read":
      if (to === false) return `Public access blocked for ${component}`;
      if (to === true) return `Public access allowed for ${component}`;
      break;
    case "backup_days":
      if (typeof to === "number") return `Backups set to ${to} days for ${component}`;
      break;
  }
  return `${field} set to ${show(to)} for ${component}`;
}

/** "encryption: false → true". */
export function patchChange(path: string, from: unknown, to: unknown, spec: Spec): string {
  return `${describePath(path, spec).field}: ${show(from)} → ${show(to)}`;
}
