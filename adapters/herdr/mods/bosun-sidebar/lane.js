// What a lane's detail popup shows. No imports, so `node --test adapters/herdr/tests` can load it.
// The report is text an agent wrote: it is only ever shown as text, and the PR link opens only when
// the owner clicks it and only when it is an https URL.

const MAX_CHARS = 200000;

// The URL when it is a plain https URL, else null. Whitespace or a control character anywhere refuses it.
export function safeUrl(u) {
  if (typeof u !== "string" || !/^https:\/\/[^\s\u0000-\u001f\u007f]+$/.test(u)) return null;
  try { return new URL(u).protocol === "https:" ? u : null; } catch { return null; }
}

// brief.md next to a report.md path; null when the path is not a report.md.
export function briefPath(reportPath) {
  return typeof reportPath === "string" && reportPath.endsWith("/report.md") ? `${reportPath.slice(0, -"report.md".length)}brief.md` : null;
}

// report.md, else brief.md: { name, text } or { name: null, text: null } when neither can be read.
// read(path) resolves to the file's text, or null when it is missing.
export async function loadLaneDoc(reportPath, read) {
  for (const [name, path] of [["report", reportPath], ["brief", briefPath(reportPath)]]) {
    if (!path) continue;
    let text = null;
    try { text = await read(path); } catch { text = null; }
    if (typeof text === "string" && text.trim()) {
      return { name, text: text.length > MAX_CHARS ? `${text.slice(0, MAX_CHARS)}\n… (cut at ${MAX_CHARS} characters)` : text.trimEnd() };
    }
  }
  return { name: null, text: null };
}
