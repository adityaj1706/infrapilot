import { describe, expect, it } from "vitest";
import { highlightFile } from "./highlight";

// FilesView renders this HTML with dangerouslySetInnerHTML; it is safe only because Shiki escapes.
describe("highlightFile", () => {
  it("escapes HTML inside the code", async () => {
    const html = await highlightFile("storage.tf", 'bucket = "<img src=x onerror=alert(1)>"\n');
    expect(html).not.toContain("<img");
    expect(html).toContain("&#x3C;img");
  });

  it("highlights .tf files as HCL and other files as plain text", async () => {
    const tf = await highlightFile("main.tf", 'resource "aws_s3_bucket" "x" {}\n');
    expect(tf).toMatch(/<span style="color:#[0-9A-F]{6}">resource<\/span>/i);
    const txt = await highlightFile("result.txt", "<b>bold</b>");
    expect(txt).not.toContain("<b>");
  });
});
