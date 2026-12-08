// Opaque pull cursor: (tenant, generation, seq) as base64url JSON (design sections 3 and 8).

export interface Cursor {
  tenant: string;
  generation: number;
  seq: number;
  /** The tenant's `deletion_rev` when the cursor was issued: a deletion committed after that (and beyond this cursor's seq) is a gap. */
  rev?: number; // absent on cursors issued by the pre-revision encoder
}

const b64 = (s: string) => btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const unb64 = (s: string) => atob(s.replace(/-/g, "+").replace(/_/g, "/"));

export function encodeCursor(c: Cursor): string {
  return b64(JSON.stringify({ t: c.tenant, g: c.generation, s: c.seq, r: c.rev ?? 0 }));
}

/** Returns null for anything that is not a well-formed cursor. */
export function decodeCursor(text: string): Cursor | null {
  try {
    if (!/^[A-Za-z0-9_-]{1,512}$/.test(text)) return null;
    const o = JSON.parse(unb64(text));
    if (typeof o?.t !== "string" || !Number.isSafeInteger(o.g) || !Number.isSafeInteger(o.s) || o.g < 1 || o.s < 0) return null;
    const r = o.r; // undefined: issued before revisions existed
    if (r !== undefined && (!Number.isSafeInteger(r) || r < 0)) return null;
    return { tenant: o.t, generation: o.g, seq: o.s, rev: r };
  } catch {
    return null;
  }
}
