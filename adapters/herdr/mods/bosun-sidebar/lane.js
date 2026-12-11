// What a lane's detail popup shows. No imports, so `node --test adapters/herdr/tests` can load it.
// The report is text an agent wrote: it is only ever shown as text, and the PR link opens only when
// the owner clicks it and only when it is a plain GitHub pull request URL.

const MAX_CHARS = 200000;
const BIDI = /[‪-‮⁦-⁩]/;

// The URL when it is https://github.com/<owner>/<repo>/pull/<n> with no userinfo, port, query or
// fragment, else null.
export function safeUrl(u) {
  if (typeof u !== "string" || BIDI.test(u) || !/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/\d+$/.test(u)) return null;
  try {
    const url = new URL(u);
    return url.protocol === "https:" && !url.username && !url.password && !url.port ? u : null;
  } catch { return null; }
}

// doc: { name: "report" | "brief", path } from status (the core has checked it is a plain file).
// read(path) resolves to the file's text, or null when it is missing. -> { name, text } or nulls.
export async function loadLaneDoc(doc, read) {
  if (!doc || typeof doc.path !== "string") return { name: null, text: null };
  let text = null;
  try { text = await read(doc.path); } catch { text = null; }
  if (typeof text !== "string" || !text.trim()) return { name: null, text: null };
  return { name: doc.name === "brief" ? "brief" : "report",
    text: text.length > MAX_CHARS ? `${text.slice(0, MAX_CHARS)}\n… (cut at ${MAX_CHARS} characters)` : text.trimEnd() };
}

// The text as lines to draw one by one: headings, bullets (marker apart, so a wrapped line hangs) and
// plain lines. Nothing is parsed as markup; every text is drawn as a string.
export function docLines(text) {
  return String(text).split("\n").map((raw) => {
    const line = raw.replace(/\s+$/, "").replace(/\t/g, "    ");
    if (!line) return { kind: "blank", indent: 0, marker: null, text: "" };
    const indent = line.length - line.trimStart().length;
    const body = line.trimStart();
    if (/^#{1,6} /.test(body)) return { kind: "heading", indent: 0, marker: null, text: body };
    const m = /^([-*]|\d+\.) (.*)$/.exec(body);
    if (m) return { kind: "bullet", indent, marker: m[1] === "*" ? "-" : m[1], text: m[2] };
    return { kind: "text", indent, marker: null, text: body };
  });
}
