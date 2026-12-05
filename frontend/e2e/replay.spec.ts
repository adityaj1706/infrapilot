/**
 * The whole product against the real stack in replay mode: real API, worker,
 * PostgreSQL and sandbox (terraform + checkov); recorded LLM and Infracost answers
 * and a fake pull request. No network beyond localhost is needed.
 */
import { expect, test } from "@playwright/test";

const unique = (prefix: string) => `${prefix}-${Date.now().toString(36)}`;

async function createProject(page: import("@playwright/test").Page, name: string, repo = "e2e/replay-demo") {
  await page.goto("/");
  await page.getByLabel("New project name").fill(name);
  await page.getByLabel("GitHub repository").fill(repo);
  await page.getByRole("button", { name: "Create", exact: true }).click();
  await expect(page.getByRole("button", { name: `Delete project ${name}` })).toBeVisible();
}

test("prompt -> READY -> reasons -> approve -> fake PR link", async ({ page }) => {
  // The sandbox takes ~30 s under amd64 emulation on Apple Silicon, a few seconds natively.
  test.setTimeout(240_000);
  await createProject(page, unique("e2e-replay"));

  await page.getByRole("textbox").and(page.locator("textarea")).fill(
    "A private S3 bucket called release-artifacts, and a Postgres 16 database called orders on db.t4g.small with 50 GB of storage.");
  await page.getByRole("button", { name: "Submit" }).click();
  await expect(page).toHaveURL(/\/runs\/[0-9a-f-]{36}$/);

  // Labelled as a replay before anything else can be mistaken for a real run.
  await expect(page.getByText("Replay mode: recorded responses.")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("complementary").getByText("Replay mode: recorded responses")).toBeVisible();

  await expect(page.locator("header").getByText("Ready", { exact: true })).toBeVisible({ timeout: 200_000 });
  await expect(page.getByRole("complementary").getByText("Parsed by replay.", { exact: false })).toBeVisible();

  // The approval gate is real: one reason per open finding (the recording has one needs_user).
  await page.getByRole("button", { name: /^Findings/ }).click();
  const create = page.getByRole("button", { name: "Create pull request" });
  await expect(create).toBeDisabled();
  const boxes = page.getByLabel("Why you accept this finding");
  await expect(boxes.first()).toBeVisible();
  const n = await boxes.count();
  expect(n).toBeGreaterThan(0);
  for (let i = 0; i < n; i++) await boxes.nth(i).fill("Accepted for the e2e test: a dev database in replay mode.");
  await expect(create).toBeEnabled();
  await create.click();

  const bar = page.locator("footer").filter({ hasText: "Pull request opened" });
  await expect(bar).toBeVisible({ timeout: 30_000 });
  await expect(bar.getByRole("link", { name: "#1" })).toHaveAttribute("href", /^https:\/\/replay\.invalid\/e2e\/replay-demo\/pull\/1$/);
  await expect(bar).toContainText("replay mode: not a real pull request");
  await expect(page.locator("header").getByText("Published", { exact: true })).toBeVisible();

  // The Cost tab shows the recorded estimate.
  await page.getByRole("button", { name: "Cost" }).click();
  await expect(page.getByText("$29.11 / month")).toBeVisible();
});

test("delete a throwaway project", async ({ page }) => {
  const name = unique("e2e-throwaway");
  await createProject(page, name, "");
  await page.getByRole("button", { name: `Delete project ${name}` }).click();

  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText(
    "This permanently deletes the project and all its runs. Pull requests already opened on GitHub are not affected.");
  const confirm = dialog.getByRole("button", { name: "Delete", exact: true });
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel("Project name to confirm").fill(name.slice(0, -1)); // almost
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel("Project name to confirm").fill(name);
  await expect(confirm).toBeEnabled();
  await confirm.click();

  await expect(dialog).toBeHidden();
  await expect(page.getByText(name)).toHaveCount(0);
  await page.reload(); // gone on the server, not just from the page
  await expect(page.getByRole("heading", { name: "Projects" })).toBeVisible();
  await expect(page.getByText(name)).toHaveCount(0);
});
