/** Plain text for the review panel. Never returns markup.

The API already strips scripts and remote images. This runs again so a
stored tag cannot become an element if that response is ever raw HTML.
A body that is already text, including a short stored snippet, is unchanged.
*/

export function emailDisplayText(value: string | null | undefined): string {
  if (value == null) return "";
  const trimmed = value.trim();
  if (!trimmed) return "";
  if (!/<\s*\/?\s*[a-zA-Z!][^>]*>/.test(trimmed)) return trimmed;
  // New expressions each call. A shared /g pattern would keep lastIndex.
  return trimmed
    .replace(
      /<(script|style|iframe|object|embed|svg|math|noscript|template)\b[^>]*>[\s\S]*?<\/\1>/gi,
      "",
    )
    .replace(/<(img|picture|source|video|audio|link|meta|base)\b[^>]*\/?>/gi, "")
    .replace(/<\/?[a-zA-Z!][^>]*>/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .replace(/[ \t]{2,}/g, " ")
    .trim();
}
