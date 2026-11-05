const { expect, test } = require("@playwright/test");

const { submitAndWait, csrfToken, login, resetSession, reveal } = require("./helpers");

// A one-page PDF with an exact cross-reference table: uploads are parsed strictly (governance/services/files.py).
function onePagePdf() {
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>",
  ];
  let body = "%PDF-1.4\n";
  const offsets = objects.map((object, index) => {
    const offset = body.length;
    body += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return offset;
  });
  const xref = body.length;
  body += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  body += offsets.map(offset => `${String(offset).padStart(10, "0")} 00000 n \n`).join("");
  body += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return Buffer.from(body);
}

test("a guiding document revision is approved by another governance manager and becomes current", async ({ page }) => {
  test.setTimeout(90000);
  page.on("dialog", dialog => dialog.accept());
  const suffix = Date.now().toString(36);
  const code = `POL-PW-${suffix}`.toUpperCase();
  const title = `Acceptance access policy ${suffix}`;
  const file = onePagePdf();

  // 1. The author creates the document, then its first revision with a PDF and a mapped control.
  await login(page, "bruno.governanca");
  await page.goto("/manage/governance/guiding-documents/create/");
  await page.getByLabel("Code").fill(code);
  await page.getByLabel("Document type").selectOption({ label: "Policy" });
  await page.locator("#id_owner").selectOption({ label: "Bruno Governanca (bruno.governanca)" });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`Revision of ${code}`);
  await page.getByLabel("Reference").fill(`RES-${suffix}`);
  await page.getByLabel("Title").fill(title);
  await page.getByLabel("Summary").fill("Who may access internal systems and how access is reviewed.");
  await page.getByLabel("Issuer").fill("ICT Governance Committee");
  await (await reveal(page.locator("#id_catalog_release"))).selectOption(
    await page.locator("#id_catalog_release option").filter({ hasText: "SCF 2026.2" }).first().getAttribute("value")
  );
  await page.locator("#id_controls").fill("IAC-16");
  await page.locator('[data-control-option][data-control-code="IAC-16"]').click();
  await expect(page.locator('#id_controls_selected input[name="controls"]')).toHaveCount(1);
  await page.locator("#id_source_kind").selectOption({ label: "PDF file" });
  await page.locator("#id_file").setInputFiles({ name: "access-policy.pdf", mimeType: "application/pdf", buffer: file });
  await submitAndWait(page, page.getByRole("button", { name: "Save", exact: true }));
  await expect(page.getByText("Review of the document saved as draft.")).toBeVisible();
  const documentUrl = new URL(page.url()).pathname;
  const revision = page.locator("details.version-row").filter({ hasText: `Revision 1 · ${title}` });
  await expect(revision.locator(":scope > summary")).toContainText("Draft");
  const revisionId = (await revision.getAttribute("id")).replace("revision-", "");

  // 2. Segregation: the author is not offered as reviewer, sees no approval and is refused one.
  await revision.locator("summary", { hasText: "Send for review" }).click();
  const reviewer = revision.locator('select[name="reviewer"]');
  await expect(reviewer.locator("option", { hasText: "Bruno Governanca" })).toHaveCount(0);
  await reviewer.selectOption({ label: "Diego Arquiteto" });
  await submitAndWait(page, revision.getByRole("button", { name: "Send for review", exact: true }));
  await expect(page.getByText("Review sent for independent approval.")).toBeVisible();
  await expect(revision.locator(":scope > summary")).toContainText("In review");
  await expect(revision.getByText("Waiting for Diego Arquiteto").first()).toBeVisible();
  await expect(revision.getByRole("button", { name: "Approve revision" })).toHaveCount(0);
  // The request follows the redirect back to the document, which carries the refusal.
  const refused = await page.request.post(`/manage/governance/guiding-documents/revisions/${revisionId}/approve/`, {
    headers: { "X-CSRFToken": await csrfToken(page) },
  });
  expect(refused.status()).toBe(200);
  expect(await refused.text()).toContain("Only the designated reviewer can decide this item.");
  await page.reload();
  await expect(revision.locator(":scope > summary")).toContainText("In review");

  // 3. Another governance manager, the designated reviewer, approves it.
  await resetSession(page);
  await login(page, "diego.arquiteto");
  await page.goto(documentUrl);
  await submitAndWait(page, revision.getByRole("button", { name: "Approve revision", exact: true }));
  await expect(page.getByText("Document revision approved.")).toBeVisible();

  // 4. The approved revision is current and its PDF downloads intact.
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(title);
  const current = page.locator("section.panel").filter({ has: page.getByRole("heading", { name: "Current approved revision" }) });
  await expect(current.locator(".ui-badge")).toHaveText("Approved");
  await expect(revision.locator(":scope > summary")).toContainText("Approved");
  const download = await page.request.get(await revision.getByRole("link", { name: /^Download PDF/ }).getAttribute("href"));
  expect(download.status()).toBe(200);
  expect(download.headers()["content-type"]).toBe("application/pdf");
  expect(Buffer.compare(await download.body(), file)).toBe(0);
});
