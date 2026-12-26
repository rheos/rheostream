/** A job posting's attachments as the job page shows them: what each file is,
 * whether it was read, and a read file's text. The name and the text are the
 * client's own words, shown as text only. */
import { row, rows, str, unwrapped } from "./data";

export interface AttachmentView {
  name: string;
  kind: string;
  size: string;
  read: boolean;
  /** "Read", or why it was not, in a few words. */
  state: string;
  text: string;
}

/** The server's kinds, by name. Pairs, not an object literal: one kind is named
 * for a word the module boundary check reserves as an identifier. */
const KINDS = new Map<string, string>([
  ["text", "Text"],
  ["image", "Image"],
  ["pdf", "PDF"],
  ["document", "Document"],
  ["spreadsheet", "Spreadsheet"],
  ["presentation", "Presentation"],
  ["audio", "Audio"],
  ["video", "Video"],
  ["archive", "Archive"],
]);
/** Why a file was not read; a code it does not know shows as "Not read". */
const NOT_READ: Record<string, string> = {
  not_text: "Not read: only plain text files are read",
  too_large: "Not read: too large",
  over_limit: "Not read: only the first few text files are read",
  no_link: "Not read: no download address",
  host_not_allowed: "Not read: reading attachments is not set up",
  no_time: "Not read: the feed run ran out of time",
  expired: "Not read: the download was refused",
  http_error: "Not read: the download failed",
  wrong_type: "Not read: not a text file",
  undecodable: "Not read: not readable text",
  empty: "Not read: the file is empty",
  timeout: "Not read: the download timed out",
  unavailable: "Not read: the download failed",
};

/** A size as a file listing shows it: bytes, KB or MB (decimal). */
export function sizeLabel(bytes: unknown): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1000) return `${bytes} bytes`;
  if (bytes < 1_000_000) return `${Math.round(bytes / 1000)} KB`;
  return `${(bytes / 1_000_000).toFixed(1)} MB`;
}

/** The single-job read's ``attachments`` as rows to show; anything else is no
 * attachments. */
export function attachmentsOf(value: unknown): AttachmentView[] {
  return rows(value).map((entry) => {
    const item = row(entry);
    const text = unwrapped(str(item.text));
    const read = item.read === true && text.trim() !== "";
    const status = str(item.status);
    return {
      name: str(item.name) || "attachment",
      kind: KINDS.get(str(item.kind)) ?? "File",
      size: sizeLabel(item.size_bytes),
      read,
      state: read
        ? item.truncated === true
          ? "Read: the first part only"
          : "Read"
        : (NOT_READ[status] ?? "Not read"),
      text: read ? text : "",
    };
  });
}

/** "2 files attached, 1 read", for the list's heading. */
export function attachmentSummary(items: AttachmentView[]): string {
  const read = items.filter((item) => item.read).length;
  const files = items.length === 1 ? "1 file attached" : `${items.length} files attached`;
  return `${files}, ${read === 0 ? "none read" : `${read} read`}`;
}
