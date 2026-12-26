import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  attachmentsOf,
  attachmentSummary,
  sizeLabel,
} from "./attachments";
import { ProposalWorkflow } from "./proposal-workflow";

const REF = "leads.opportunity:01a133b6-b93c-73c0-975f-cf6437992a85";
const BRIEF = "Example brief for a fictional bakery site.\nFive pages.";
const LISTED = [
  {
    name: "storefront.jpg",
    size_bytes: 2_941_224,
    kind: "image",
    status: "not_text",
    read: false,
    truncated: false,
    text: null,
  },
  {
    name: "brief.txt",
    size_bytes: 4_167,
    kind: "text",
    status: "read",
    read: true,
    truncated: false,
    text: BRIEF,
  },
];

function render(attachments: unknown) {
  return renderToStaticMarkup(
    <ProposalWorkflow
      submit={vi.fn(async () => ({ state: "ok" as const, result: {} }))}
      opportunityRef={REF}
      proposal={{ state: "idle", sections: [], questions: "" }}
      posting="An example posting."
      attachments={attachmentsOf(attachments)}
    />,
  );
}

describe("a posting's attached files", () => {
  it("reads the job's attachments into rows to show", () => {
    expect(attachmentsOf(LISTED)).toEqual([
      {
        name: "storefront.jpg",
        kind: "Image",
        size: "2.9 MB",
        read: false,
        state: "Not read: only plain text files are read",
        text: "",
      },
      {
        name: "brief.txt",
        kind: "Text",
        size: "4 KB",
        read: true,
        state: "Read",
        text: BRIEF,
      },
    ]);
    expect(attachmentSummary(attachmentsOf(LISTED))).toBe(
      "2 files attached, 1 read",
    );
    expect(attachmentSummary(attachmentsOf([LISTED[0]]))).toBe(
      "1 file attached, none read",
    );
  });

  it("treats anything that is not a list of files as no attachments", () => {
    for (const value of [undefined, null, "brief.txt", 7, {}]) {
      expect(attachmentsOf(value)).toEqual([]);
    }
  });

  it("says why a file was not read, and falls back for a new code", () => {
    const state = (status: string) =>
      attachmentsOf([{ name: "a.txt", kind: "text", status }])[0]!.state;
    expect(state("expired")).toBe("Not read: the download was refused");
    expect(state("too_large")).toBe("Not read: too large");
    expect(state("host_not_allowed")).toBe(
      "Not read: reading attachments is not set up",
    );
    expect(state("a_code_added_later")).toBe("Not read");
    // Marked read with no text is not shown as read.
    expect(
      attachmentsOf([{ name: "a.txt", status: "read", read: true, text: "" }])[0],
    ).toMatchObject({ read: false, text: "", kind: "File" });
  });

  it("says when only the first part of a long file was kept", () => {
    const [long] = attachmentsOf([{ ...LISTED[1], truncated: true }]);
    expect(long!.state).toBe("Read: the first part only");
  });

  it("drops the feed's wrapper tag from a file's text", () => {
    const [wrapped] = attachmentsOf([
      {
        ...LISTED[1],
        text: "<untrusted_participant_content>\nInside.\n</untrusted_participant_content>",
      },
    ]);
    expect(wrapped!.text).toBe("Inside.");
  });

  it("labels sizes as a file listing does", () => {
    expect(sizeLabel(0)).toBe("0 bytes");
    expect(sizeLabel(999)).toBe("999 bytes");
    expect(sizeLabel(4_167)).toBe("4 KB");
    expect(sizeLabel(2_941_224)).toBe("2.9 MB");
    expect(sizeLabel(null)).toBe("");
    expect(sizeLabel(-1)).toBe("");
  });

  it("shows on the job page which files exist and which were read", () => {
    const html = render(LISTED);
    expect(html).toContain("2 files attached, 1 read");
    expect(html).toContain("storefront.jpg");
    expect(html).toContain("Image · 2.9 MB");
    expect(html).toContain("Not read: only plain text files are read");
    expect(html).toContain("brief.txt");
    expect(html).toContain("Text · 4 KB");
    expect(html).toContain("Show the text");
    expect(html).toContain("Example brief for a fictional bakery site.");
    // One disclosure, for the one file that was read.
    expect(html.match(/Show the text/g)).toHaveLength(1);
  });

  it("shows a file's name and text as text, never as markup", () => {
    const html = render([
      {
        name: "<img src=x onerror=alert(1)>.txt",
        kind: "text",
        status: "read",
        read: true,
        text: "<script>alert(1)</script>",
      },
    ]);
    expect(html).not.toContain("<script>");
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;script&gt;");
  });

  it("shows nothing for a posting with no attachment", () => {
    const html = render([]);
    expect(html).not.toContain("attached");
    expect(html).toContain("An example posting.");
  });
});
