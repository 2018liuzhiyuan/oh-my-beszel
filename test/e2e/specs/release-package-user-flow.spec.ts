import { mkdir, writeFile } from "node:fs/promises"
import { expect, type Locator, type Page, test } from "@playwright/test"

const email = process.env.BESZEL_E2E_EMAIL ?? "portable-e2e@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Portable-E2E-2026!"
const outputDirectory = process.env.BESZEL_E2E_OUTPUT_DIR
const releaseUrls = parseReleaseUrls(process.env.BESZEL_RELEASE_BASE_URLS)

if (!outputDirectory) throw new Error("BESZEL_E2E_OUTPUT_DIR is required")
if (releaseUrls.length < 2) throw new Error("BESZEL_RELEASE_BASE_URLS must contain at least two release URLs")

function parseReleaseUrls(raw: string | undefined): string[] {
	if (!raw) return []
	const parsed = JSON.parse(raw) as unknown
	if (!Array.isArray(parsed) || !parsed.every((value) => typeof value === "string")) {
		throw new Error("BESZEL_RELEASE_BASE_URLS must be a JSON string array")
	}
	for (const value of parsed) {
		if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(value) || value.endsWith(":8090")) {
			throw new Error(`Release E2E requires isolated loopback URLs, got ${value}`)
		}
	}
	return parsed
}

function systemRow(page: Page, name: string): Locator {
	return page.locator("tr[data-system-id]").filter({ hasText: name })
}

type RuntimeCapture = {
	readonly issues: string[]
	readonly benignKnown404s: string[]
	allowKnown404Until: number
}

function monitorRuntime(page: Page, runtime: RuntimeCapture) {
	page.on("pageerror", (error) => {
		const message = `pageerror: ${error.message}`
		if (Date.now() <= runtime.allowKnown404Until && error.message === "The requested resource wasn't found.") {
			runtime.benignKnown404s.push(message)
			return
		}
		runtime.issues.push(message)
	})
	page.on("console", (message) => {
		if (message.type() !== "error") return
		const text = message.text()
		const expectedAuthTransition = text.includes("status of 401 (Unauthorized)")
		const expectedFirstUserSettingsLookup = text.includes("get settings ClientResponseError 404:")
		const expectedKnown404 = Date.now() <= runtime.allowKnown404Until && text.includes("server responded with a status of 404")
		if (expectedKnown404) runtime.benignKnown404s.push(`console: ${text}`)
		else if (!expectedAuthTransition && !expectedFirstUserSettingsLookup) runtime.issues.push(`console: ${text}`)
	})
	page.on("response", (response) => {
		if (response.status() >= 500) runtime.issues.push(`http ${response.status()}: ${response.url()}`)
	})
}

async function authenticate(page: Page, baseUrl: string) {
	await page.goto(`${baseUrl}/`)
	const emailInput = page.locator('input[name="email"]')
	const addSystem = page.getByRole("button", { name: "Add System" })
	await expect(emailInput.or(addSystem)).toBeVisible({ timeout: 20_000 })
	if (await emailInput.isVisible()) {
		await emailInput.fill(email)
		await page.locator('input[name="password"]').fill(password)
		const confirmation = page.locator('input[name="passwordConfirm"]')
		if (await confirmation.isVisible()) await confirmation.fill(password)
		await page.locator("form button").click()
	}
	await expect(addSystem).toBeVisible({ timeout: 20_000 })
}

async function openRowMenu(row: Locator) {
	await row.getByRole("button", { name: "Open menu" }).click()
}

async function exerciseRelease(page: Page, baseUrl: string, index: number, runtime: RuntimeCapture) {
	const name = `release-user-flow-${index + 1}`
	const editedName = `${name}-edited`
	const agentPort = String(45910 + index)
	const editedPort = String(46910 + index)

	await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin: baseUrl })
	await authenticate(page, baseUrl)

	await page.getByRole("button", { name: "Add System" }).click()
	await expect(page.getByRole("dialog", { name: "Add System" })).toBeVisible()
	await page.locator("#name").fill(name)
	await page.locator("#host").fill("127.0.0.1")
	await page.locator("#port").fill(agentPort)
	await page.getByRole("button", { name: "Copy docker compose" }).click()
	const copiedInstall = await page.evaluate(() => navigator.clipboard.readText())
	expect(copiedInstall).toContain(`LISTEN: ${agentPort}`)
	expect(copiedInstall).toContain(`HUB_URL: ${baseUrl}`)
	expect(copiedInstall).toMatch(/TOKEN: \S+/)
	await page.getByRole("button", { name: "Add System", exact: true }).last().click()

	let row = systemRow(page, name)
	await expect(row).toBeVisible({ timeout: 20_000 })
	runtime.allowKnown404Until = Date.now() + 10_000
	await row.getByRole("link", { name, exact: true }).filter({ hasText: name }).click()
	await expect(page).toHaveURL(/\/system\//)
	await expect(page.getByRole("heading", { name, exact: true })).toBeVisible()
	await page.getByRole("link", { name: "Home" }).click()
	await page.waitForTimeout(500)
	runtime.allowKnown404Until = 0

	row = systemRow(page, name)
	await openRowMenu(row)
	await page.getByRole("menuitem", { name: "Edit" }).click()
	await expect(page.getByRole("dialog", { name: "Edit System" })).toBeVisible()
	await page.locator("#name").fill(editedName)
	await page.locator("#port").fill(editedPort)
	await page.getByRole("button", { name: "Save System" }).click()
	row = systemRow(page, editedName)
	await expect(row).toBeVisible({ timeout: 20_000 })

	await openRowMenu(row)
	await page.getByRole("menuitem", { name: "Pause" }).click()
	await expect(row).toHaveClass(/opacity-50/)
	await openRowMenu(row)
	await expect(page.getByRole("menuitem", { name: "Resume" })).toBeVisible()
	await page.getByRole("menuitem", { name: "Resume" }).click()
	await expect(row).not.toHaveClass(/opacity-50/)

	await page.getByRole("button", { name: "Search" }).click()
	await expect(page.locator("[cmdk-input]")).toBeVisible()
	await page.locator("[cmdk-input]").fill(editedName)
	await expect(page.getByLabel("Suggestions").getByText(editedName, { exact: true })).toBeVisible()
	await page.keyboard.press("Escape")

	await page.getByRole("button", { name: "Switch theme" }).click()
	await expect(page.locator("html")).toHaveClass(/dark/)
	await page.getByRole("button", { name: "Language" }).click()
	await page.getByRole("menuitem", { name: /简体中文/ }).click()
	await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN")
	await page.getByRole("button", { name: /语言|Language/ }).click()
	await page.getByRole("menuitem", { name: /English/ }).click()
	await expect(page.locator("html")).toHaveAttribute("lang", "en")

	await page.locator('a[aria-label="Settings"]').click()
	for (const path of ["general", "notifications", "tokens", "alert-history", "heartbeat", "logs", "config"]) {
		await page.locator(`nav a[href="/settings/${path}"]`).click()
		await expect(page).toHaveURL(new RegExp(`/settings/${path}$`))
	}

	await page.goto(`${baseUrl}/`)
	await page.getByRole("button", { name: "User Actions" }).click()
	await page.getByRole("menuitem", { name: "Log Out" }).click()
	await expect(page.locator('input[name="email"]')).toBeVisible()
	await authenticate(page, baseUrl)

	row = systemRow(page, editedName)
	await expect(row).toBeVisible()
	await openRowMenu(row)
	await page.getByRole("menuitem", { name: "Delete" }).click()
	await expect(page.getByRole("alertdialog")).toContainText(editedName)
	runtime.allowKnown404Until = Date.now() + 5_000
	await page.getByRole("button", { name: "Continue" }).click()
	await expect(row).toHaveCount(0)
	await page.waitForTimeout(500)
	runtime.allowKnown404Until = 0

	await page.screenshot({
		path: `${outputDirectory}/release-port-${new URL(baseUrl).port}.png`,
		fullPage: true,
		animations: "disabled",
	})

	return { baseUrl, agentPort, editedPort, completed: true }
}

test("two extracted release installs survive port changes and complete the user workflow", async ({ page }) => {
	test.setTimeout(480_000)
	const runtime: RuntimeCapture = { issues: [], benignKnown404s: [], allowKnown404Until: 0 }
	monitorRuntime(page, runtime)
	await page.addInitScript(() => {
		localStorage.setItem("lang", "en")
		localStorage.setItem("ui-theme", "light")
	})
	await mkdir(outputDirectory, { recursive: true })

	const results = []
	for (const [index, baseUrl] of releaseUrls.entries()) {
		results.push(await exerciseRelease(page, baseUrl, index, runtime))
	}

	await writeFile(`${outputDirectory}/release-user-flow.json`, JSON.stringify({ results, ...runtime }, null, 2), "utf8")
	expect(runtime.issues, "no browser runtime errors across release ports").toEqual([])
})
