import { writeFile } from "node:fs/promises"
import { expect, type APIRequestContext, type Page, type Locator, test } from "@playwright/test"

function object(value: unknown): Record<string, unknown> {
	if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error("Expected API object")
	return Object.fromEntries(Object.entries(value))
}
function string(value: unknown): string {
	if (typeof value !== "string") throw new Error("Expected API string")
	return value
}
function stringOrEmpty(value: unknown): string {
	return typeof value === "string" ? value : ""
}
async function api(request: APIRequestContext, token: string, path: string, method = "GET", data?: object): Promise<unknown> {
	const response = await request.fetch(path, { method, headers: { Authorization: token }, data })
	expect(response.ok(), `${method} ${path}: ${await response.text()}`).toBeTruthy()
	return response.status() === 204 ? null : response.json()
}
async function login(page: Page) {
	const baseURL = process.env.BESZEL_E2E_BASE_URL
	if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090")) throw new Error("An isolated loopback Hub is required")
	await page.goto("/")
	const emailInput = page.locator('input[name="email"]')
	try {
		await emailInput.waitFor({ state: "visible", timeout: 8_000 })
		await emailInput.fill(process.env.BESZEL_E2E_EMAIL ?? "ssh-token-e2e@example.com")
		await page.locator('input[name="password"]').fill(process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!")
		await page.locator("form button").click()
		await expect(emailInput).not.toBeVisible()
	} catch {
		// no form: the hub authenticates silently
	}
	const deadline = Date.now() + 15_000
	let auth: unknown = null
	while (Date.now() < deadline) {
		auth = await page.evaluate(() => {
			try {
				return JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")
			} catch {
				return null
			}
		})
		if (auth && typeof auth === "object" && "token" in (auth as Record<string, unknown>)) break
		auth = null
		await page.waitForTimeout(500)
	}
	if (!auth) throw new Error("Authentication did not complete")
	const record = object(auth)
	return { token: string(record.token), user: string(object(record.record).id) }
}
async function capture(page: Page, label: string) {
	await page.evaluate(() => document.fonts.ready)
	await page.screenshot({ path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/${label}.png`, animations: "disabled" })
}

function systemRow(page: Page, system: string): Locator {
	return page.locator(`tr[data-system-id="${system}"]`)
}

async function tokenRecords(request: APIRequestContext, token: string, system: string): Promise<unknown[]> {
	const filter = encodeURIComponent(`system = "${system}"`)
	const result = object(await api(request, token, `/api/collections/fingerprints/records?filter=${filter}`))
	return (result.items ?? []) as unknown[]
}

async function openEditDialog(page: Page, row: Locator) {
	await row.getByRole("button", { name: "Open menu" }).click()
	await page.getByRole("menuitem", { name: "Edit" }).click()
}

test("SSH import assigns a token and legacy token-less systems self-heal on edit", async ({ page, request }) => {
	test.setTimeout(240_000)
	const pageErrors: string[] = []
	page.on("pageerror", (error) => pageErrors.push(error.message))
	await page.setViewportSize({ width: 1280, height: 900 })
	const { token, user } = await login(page)

	// Given: a system created without a fingerprints record, matching what the
	// SSH host manager produced before the fix.
	const legacy = object(
		await api(request, token, "/api/collections/systems/records", "POST", {
			name: "token-qa-legacy",
			host: "127.0.0.1",
			port: "1",
			users: [user],
			status: "pending",
		})
	)
	const legacyId = string(legacy.id)
	expect(await tokenRecords(request, token, legacyId), "fixture starts without a token").toHaveLength(0)

	// Then: opening the edit dialog mints and persists a token.
	await page.goto("/")
	await expect(systemRow(page, legacyId)).toBeVisible()
	await openEditDialog(page, systemRow(page, legacyId))
	await expect
		.poll(async () => stringOrEmpty(await page.locator("#tkn").inputValue()), { timeout: 20_000 })
		.not.toBe("")
	const legacyToken = await page.locator("#tkn").inputValue()
	expect(legacyToken.length, "token must satisfy the fingerprints schema minimum").toBeGreaterThanOrEqual(9)
	const legacyRecords = await tokenRecords(request, token, legacyId)
	expect(legacyRecords).toHaveLength(1)
	expect(string(object(legacyRecords[0]).token)).toBe(legacyToken)
	await capture(page, "legacy-backfilled-token")
	await page.keyboard.press("Escape")
	await expect(page.locator("#tkn")).toBeHidden()

	// Given: an SSH config with one concrete host on an unreachable port, so
	// agent auto-deployment fails harmlessly after import.
	const outputDirectory = process.env.BESZEL_E2E_OUTPUT_DIR ?? "."
	const sshConfigPath = `${outputDirectory}/ssh-config`
	await writeFile(
		sshConfigPath,
		[
			"Host token-qa-node",
			"  HostName 127.0.0.1",
			"  Port 1",
			"  User token-qa",
			"Host gpu-alpha",
			"  HostName 10.0.0.10",
			"Host gpu-beta",
			"  HostName compute-beta.internal",
			"Host meta-01",
			"  HostName 10.240.16.7",
			"",
		].join("\n"),
		"utf8"
	)

	// When: the host is imported through the SSH tab of the add-system dialog.
	await page.getByRole("button", { name: "Add System" }).click()
	await page.getByRole("tab", { name: "SSH" }).click()
	await page.locator("#ssh-config-path").fill(sshConfigPath)
	await page.getByRole("button", { name: "Reload SSH config" }).click()
	const hostSearch = page.getByRole("searchbox", { name: "Search SSH hosts" })
	await hostSearch.fill("gpu-")
	await expect(page.getByRole("checkbox", { name: /gpu-alpha/ })).toBeVisible()
	await expect(page.getByRole("checkbox", { name: /gpu-beta/ })).toBeVisible()
	await expect(page.getByRole("checkbox", { name: /meta-01/ })).toBeHidden()
	await hostSearch.fill("/^meta-\\d+$/")
	await expect(page.getByRole("checkbox", { name: /meta-01/ })).toBeVisible()
	await expect(page.getByRole("checkbox", { name: /gpu-alpha/ })).toBeHidden()
	await hostSearch.fill("/[/")
	await expect(hostSearch).toHaveAttribute("aria-invalid", "true")
	await expect(page.getByText("Invalid regular expression.")).toBeVisible()
	await page.getByRole("button", { name: "Clear" }).click()
	await hostSearch.fill("token-")
	await page.getByRole("button", { name: "Select all" }).click()
	const nodeCheckbox = page.getByRole("checkbox", { name: /token-qa-node/ })
	await expect(nodeCheckbox).toBeVisible()
	await expect(nodeCheckbox).toBeChecked()
	await page.getByRole("button", { name: /Import selected/ }).click()
	await expect(page.getByRole("dialog").locator("output")).toContainText("1 systems imported.", { timeout: 30_000 })

	// Then: the imported system has exactly one fingerprints record with a token.
	const filter = encodeURIComponent('name = "token-qa-node"')
	const imported = object(await api(request, token, `/api/collections/systems/records?filter=${filter}`))
	const importedItems = (imported.items ?? []) as unknown[]
	expect(importedItems).toHaveLength(1)
	const importedId = string(object(importedItems[0]).id)
	const importedRecords = await tokenRecords(request, token, importedId)
	expect(importedRecords).toHaveLength(1)
	const importedToken = string(object(importedRecords[0]).token)
	expect(importedToken.length).toBeGreaterThanOrEqual(9)
	await capture(page, "ssh-import-feedback")

	// And: after a reload (empty token cache) the edit dialog shows the stored token.
	await page.keyboard.press("Escape")
	await page.goto("/")
	await expect(systemRow(page, importedId)).toBeVisible()
	await openEditDialog(page, systemRow(page, importedId))
	await expect
		.poll(async () => stringOrEmpty(await page.locator("#tkn").inputValue()), { timeout: 20_000 })
		.toBe(importedToken)
	await capture(page, "ssh-imported-edit-token")

	expect(pageErrors, "no unexpected page errors").toEqual([])
})
