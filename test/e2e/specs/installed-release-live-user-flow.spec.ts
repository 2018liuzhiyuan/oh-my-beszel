import { mkdir, writeFile } from "node:fs/promises"
import { expect, type APIRequestContext, type Locator, type Page, test } from "@playwright/test"

const email = required("BESZEL_E2E_EMAIL")
const password = required("BESZEL_E2E_PASSWORD")
const outputDirectory = required("BESZEL_E2E_OUTPUT_DIR")
const systemName = required("BESZEL_E2E_SYSTEM_NAME")
const firstPort = required("BESZEL_E2E_AGENT_PORT_A")
const secondPort = required("BESZEL_E2E_AGENT_PORT_B")
const editedName = `${systemName}-port-b`

function required(name: string): string {
	const value = process.env[name]
	if (!value) throw new Error(`${name} is required`)
	return value
}

function object(value: unknown): Record<string, unknown> {
	if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Expected object")
	return value as Record<string, unknown>
}

function string(value: unknown): string {
	if (typeof value !== "string") throw new Error("Expected string")
	return value
}

async function api(
	request: APIRequestContext,
	token: string,
	path: string,
	method = "GET",
	data?: object,
): Promise<unknown> {
	const response = await request.fetch(path, {
		method,
		data,
		headers: { Authorization: token },
	})
	if (response.status() === 404 && method === "GET") return null
	expect(response.ok(), `${method} ${path}: ${response.status()} ${await response.text()}`).toBeTruthy()
	if (response.status() === 204) return null
	return response.json()
}

async function authenticate(page: Page) {
	await page.goto("/")
	const addSystem = page.getByRole("button", { name: "Add System" })
	const emailInput = page.locator('input[name="email"]')
	await expect(emailInput.or(addSystem)).toBeVisible({ timeout: 20_000 })
	if (await emailInput.isVisible()) {
		await emailInput.fill(email)
		await page.locator('input[name="password"]').fill(password)
		await page.locator("form button").click()
	}
	await expect(addSystem).toBeVisible({ timeout: 20_000 })
}

function systemRow(page: Page, name: string): Locator {
	return page.locator("tr[data-system-id]").filter({ hasText: name })
}

async function filterSystems(page: Page, name: string) {
	const filter = page.getByPlaceholder("Filter...")
	await filter.fill(name)
	await expect(filter).toHaveValue(name)
}

async function openRowMenu(row: Locator) {
	await row.getByRole("button", { name: "Open menu" }).click()
}

async function authToken(page: Page): Promise<string> {
	const auth = object(await page.evaluate(() => JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")))
	return string(auth.token)
}

async function findSystem(request: APIRequestContext, token: string, name: string): Promise<Record<string, unknown> | null> {
	const filter = encodeURIComponent(`name = "${name}"`)
	const result = object(await api(request, token, `/api/collections/systems/records?filter=${filter}&perPage=5`))
	const items = result.items
	if (!Array.isArray(items) || items.length === 0) return null
	expect(items).toHaveLength(1)
	return object(items[0])
}

async function waitForSystem(
	request: APIRequestContext,
	token: string,
	name: string,
	expectedPort: string,
	expectedStatus: string,
) {
	let record: Record<string, unknown> | null = null
	await expect
		.poll(
			async () => {
				record = await findSystem(request, token, name)
				return record ? `${string(record.port)}:${string(record.status)}` : "missing"
			},
			{ timeout: 60_000, intervals: [250, 500, 1_000, 2_000] },
		)
		.toBe(`${expectedPort}:${expectedStatus}`)
	if (!record) throw new Error(`Missing system ${name}`)
	return record
}

type RuntimeCapture = {
	readonly issues: string[]
	readonly benign404s: string[]
	allow404Until: number
}

function monitorRuntime(page: Page, runtime: RuntimeCapture) {
	page.on("pageerror", (error) => {
		if (Date.now() <= runtime.allow404Until && error.message === "The requested resource wasn't found.") {
			runtime.benign404s.push(`pageerror: ${error.message}`)
			return
		}
		runtime.issues.push(`pageerror: ${error.message}`)
	})
	page.on("console", (message) => {
		if (message.type() !== "error") return
		const text = message.text()
		const expectedAuthTransition = text.includes("status of 401 (Unauthorized)")
		const expectedSettings404 = text.includes("get settings ClientResponseError 404:")
		const expectedDelete404 = Date.now() <= runtime.allow404Until && text.includes("status of 404")
		if (expectedDelete404) runtime.benign404s.push(`console: ${text}`)
		else if (!expectedAuthTransition && !expectedSettings404) runtime.issues.push(`console: ${text}`)
	})
	page.on("response", (response) => {
		if (response.status() >= 500) runtime.issues.push(`http ${response.status()}: ${response.url()}`)
	})
}

test("installed release adds an online system, switches live ports, and deletes it", async ({ page, request }) => {
	test.setTimeout(240_000)
	const runtime: RuntimeCapture = { issues: [], benign404s: [], allow404Until: 0 }
	let token = ""
	let systemId = ""
	monitorRuntime(page, runtime)
	await mkdir(outputDirectory, { recursive: true })
	await page.addInitScript(() => {
		localStorage.setItem("lang", "en")
		localStorage.setItem("ui-theme", "light")
	})
	await page.context().grantPermissions(["clipboard-read", "clipboard-write"])

	try {
		await authenticate(page)
		token = await authToken(page)

		await page.getByRole("button", { name: "Add System" }).click()
		const dialog = page.getByRole("dialog", { name: "Add System" })
		await expect(dialog).toBeVisible()
		const manualSetup = dialog.getByRole("button", { name: "Manual setup instructions" })
		if (await manualSetup.isVisible()) await manualSetup.click()
		await dialog.getByRole("tab", { name: "Binary" }).click()
		await dialog.locator("#name").fill(systemName)
		await dialog.locator("#host").fill("127.0.0.1")
		await dialog.locator("#port").fill(firstPort)
		await dialog.getByRole("button", { name: "Copy Linux command" }).click()
		const copiedCommand = await page.evaluate(() => navigator.clipboard.readText())
		expect(copiedCommand).toContain(`-p ${firstPort}`)
		await dialog.getByRole("button", { name: "Add System", exact: true }).click()

		let record = await waitForSystem(request, token, systemName, firstPort, "up")
		systemId = string(record.id)
		await filterSystems(page, systemName)
		let row = systemRow(page, systemName)
		await expect(row).toBeVisible({ timeout: 20_000 })
		await expect.poll(() => row.getByRole("meter").count(), { timeout: 30_000 }).toBeGreaterThanOrEqual(3)

		await row.getByRole("link", { name: systemName, exact: true }).first().click()
		await expect(page.getByRole("heading", { name: systemName, exact: true })).toBeVisible()
		await expect(page.getByText("Up", { exact: true })).toBeVisible()
		await page.screenshot({ path: `${outputDirectory}/online-port-a.png`, fullPage: true, animations: "disabled" })
		await page.getByRole("link", { name: "Home" }).click()

		await filterSystems(page, systemName)
		row = systemRow(page, systemName)
		await openRowMenu(row)
		await page.getByRole("menuitem", { name: "Edit" }).click()
		const editDialog = page.getByRole("dialog", { name: "Edit System" })
		await expect(editDialog).toBeVisible()
		await editDialog.locator("#name").fill(editedName)
		await editDialog.locator("#port").fill(secondPort)
		await editDialog.getByRole("button", { name: "Save System" }).click()

		record = await waitForSystem(request, token, editedName, secondPort, "up")
		expect(string(record.id)).toBe(systemId)
		await filterSystems(page, editedName)
		row = systemRow(page, editedName)
		await expect(row).toBeVisible({ timeout: 20_000 })
		await page.reload()
		await filterSystems(page, editedName)
		row = systemRow(page, editedName)
		await expect(row).toBeVisible()
		await expect.poll(() => row.getByRole("meter").count(), { timeout: 30_000 }).toBeGreaterThanOrEqual(3)

		await openRowMenu(row)
		await page.getByRole("menuitem", { name: "Pause" }).click()
		await waitForSystem(request, token, editedName, secondPort, "paused")
		await expect(row).toHaveClass(/opacity-50/)
		await openRowMenu(row)
		await page.getByRole("menuitem", { name: "Resume" }).click()
		await waitForSystem(request, token, editedName, secondPort, "up")

		await page.getByRole("button", { name: "Search" }).click()
		await page.locator("[cmdk-input]").fill(editedName)
		await expect(page.getByLabel("Suggestions").getByText(editedName, { exact: true })).toBeVisible()
		await page.keyboard.press("Escape")

		row = systemRow(page, editedName)
		await openRowMenu(row)
		await page.getByRole("menuitem", { name: "Delete" }).click()
		await expect(page.getByRole("alertdialog")).toContainText(editedName)
		runtime.allow404Until = Date.now() + 10_000
		await page.getByRole("button", { name: "Continue" }).click()
		await expect(row).toHaveCount(0)
		await expect.poll(() => findSystem(request, token, editedName), { timeout: 20_000 }).toBeNull()

		const fingerprintFilter = encodeURIComponent(`system = "${systemId}"`)
		const fingerprints = object(
			await api(request, token, `/api/collections/fingerprints/records?filter=${fingerprintFilter}&perPage=5`),
		)
		expect(fingerprints.totalItems).toBe(0)
		runtime.allow404Until = 0

		await page.screenshot({ path: `${outputDirectory}/after-delete.png`, fullPage: true, animations: "disabled" })
		await writeFile(
			`${outputDirectory}/installed-release-live-user-flow.json`,
			JSON.stringify({ systemId, systemName, editedName, firstPort, secondPort, runtime }, null, 2),
			"utf8",
		)
		expect(runtime.issues).toEqual([])
	} finally {
		if (token) {
			for (const name of [systemName, editedName]) {
				const record = await findSystem(request, token, name).catch(() => null)
				if (record) await api(request, token, `/api/collections/systems/records/${string(record.id)}`, "DELETE")
			}
		}
	}
})
