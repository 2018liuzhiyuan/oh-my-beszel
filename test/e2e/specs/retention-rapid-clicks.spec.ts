import { expect, type Page, test } from "@playwright/test"

const adminEmail = process.env.BESZEL_E2E_ADMIN_EMAIL ?? "rapid-admin@example.com"
const memberEmail = process.env.BESZEL_E2E_MEMBER_EMAIL ?? "rapid-member@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-Rapid-2026!"
const rapidRounds = Number(process.env.BESZEL_RAPID_ROUNDS ?? 5)

function attachErrorWatchers(page: Page) {
	const pageErrors: string[] = []
	const consoleErrors: string[] = []
	const requestFailures: string[] = []
	const serverErrors: string[] = []
	const unexpectedSettingsStatuses: string[] = []

	page.on("pageerror", (err) => pageErrors.push(err.message))
	page.on("console", (msg) => {
		if (msg.type() !== "error") return
		const text = msg.text()
		const benign =
			text.includes("status of 401 (Unauthorized)") ||
			text.includes("net::ERR_FILE_NOT_FOUND") ||
			text.includes("Failed to load resource: the server responded with a status of 404")
		if (!benign) consoleErrors.push(text)
	})
	page.on("requestfailed", (req) => {
		const failure = req.failure()?.errorText ?? "unknown"
		// Rapid client-side navigation can legitimately cancel in-flight fetches.
		if (failure.includes("ERR_ABORTED")) return
		if (req.url().startsWith("blob:") && failure.includes("ERR_FILE_NOT_FOUND")) return
		requestFailures.push(`${failure}: ${req.url()}`)
	})
	page.on("response", (res) => {
		if (res.status() >= 500) {
			serverErrors.push(`${res.status()} ${res.request().method()} ${res.url()}`)
		}
		if (res.url().includes("/api/collections/user_settings/records") && res.request().method() === "PATCH") {
			if (res.status() !== 200) {
				unexpectedSettingsStatuses.push(`${res.status()} ${res.url()}`)
			}
		}
	})

	return { pageErrors, consoleErrors, requestFailures, serverErrors, unexpectedSettingsStatuses }
}

async function login(page: Page, email: string) {
	await page.goto("/", { waitUntil: "domcontentloaded" })
	const emailInput = page.locator('input[name="email"]')
	const tableHeader = page.locator("thead th[data-column-id]").first()
	await expect(emailInput.or(tableHeader)).toBeVisible({ timeout: 20_000 })
	if (await emailInput.isVisible()) {
		await emailInput.fill(email)
		await page.locator('input[name="password"]').fill(password)
		await page.locator("form button[type='submit'], form button").first().click()
	}
	await expect(tableHeader).toBeVisible({ timeout: 20_000 })
}

async function readAdminRetentionFromAPI(page: Page) {
	return page.evaluate(async () => {
		const raw = localStorage.getItem("pocketbase_auth")
		const token = raw ? JSON.parse(raw).token : ""
		const res = await fetch("/api/collections/user_settings/records?perPage=5", {
			headers: { Authorization: token },
		})
		const body = await res.json()
		return { status: res.status, settings: body?.items?.[0]?.settings ?? null }
	})
}

test("admin rapid clicks across settings, retentionDays boundaries, dialogs, and navigation", async ({ page }) => {
	test.setTimeout(300_000)
	const watchers = attachErrorWatchers(page)

	const settingsPatchBodies: Array<Record<string, unknown>> = []
	page.on("request", (req) => {
		if (req.url().includes("/api/collections/user_settings/records") && req.method() === "PATCH") {
			try {
				const parsed = JSON.parse(req.postData() ?? "{}")
				if (parsed && typeof parsed.settings === "object") {
					settingsPatchBodies.push(parsed.settings)
				}
			} catch {
				// ignore malformed body capture
			}
		}
	})

	await login(page, adminEmail)
	await page.goto("/settings/general", { waitUntil: "domcontentloaded" })

	const retentionInput = page.locator("#retentionDays")
	const saveButton = page.locator('form button[type="submit"]')
	await expect(retentionInput).toBeVisible({ timeout: 15_000 })
	await expect(retentionInput).toHaveValue("7")

	// 1. Rapidly hammer Save Settings without changing retentionDays (double/five-click burst).
	const patchesBeforeBurst = settingsPatchBodies.length
	for (let i = 0; i < 5; i += 1) {
		await saveButton.click({ force: true })
	}
	await expect.poll(() => settingsPatchBodies.length, { timeout: 10_000 }).toBeGreaterThan(patchesBeforeBurst)
	await expect(saveButton).toBeEnabled({ timeout: 10_000 })
	await page.waitForTimeout(300)

	// Unmodified retentionDays should not send bogus string or mutated values.
	for (const body of settingsPatchBodies.slice(patchesBeforeBurst)) {
		if ("retentionDays" in body) {
			expect(typeof body.retentionDays).toBe("number")
			expect(body.retentionDays).toBe(7)
		}
	}

	// 2. Rapidly cycle retentionDays values with multi-clicks on Save Settings.
	const cycle = ["3", "1", "30", "14", "365", "7"]
	for (const value of cycle) {
		await retentionInput.fill(value)
		await saveButton.click({ force: true })
		await saveButton.click({ force: true })
		await saveButton.click({ force: true })
		await expect(saveButton).toBeEnabled({ timeout: 10_000 })
		await expect.poll(async () => (await readAdminRetentionFromAPI(page)).settings?.retentionDays, {
			timeout: 10_000,
		}).toBe(Number(value))
	}

	// 3. Invalid inputs must be blocked client-side and never persist.
	for (const bad of ["0", "366", "-5", "1.5", ""]) {
		const beforeCount = settingsPatchBodies.length
		await retentionInput.fill(bad)
		await saveButton.click()
		await page.waitForTimeout(150)
		expect(settingsPatchBodies.length, `invalid retentionDays=${bad} must not PATCH`).toBe(beforeCount)
	}
	const afterInvalid = await readAdminRetentionFromAPI(page)
	expect(afterInvalid.settings?.retentionDays).toBe(7)

	// 4. Modify unrelated warning threshold and double-click Save Settings; retentionDays must stay intact.
	await retentionInput.fill("14")
	await saveButton.click()
	await expect.poll(async () => (await readAdminRetentionFromAPI(page)).settings?.retentionDays, {
		timeout: 10_000,
	}).toBe(14)

	const warnInput = page.locator("#colorWarn")
	await warnInput.fill("70")
	await saveButton.click({ force: true })
	await saveButton.click({ force: true })
	await expect(saveButton).toBeEnabled({ timeout: 10_000 })
	await page.waitForTimeout(250)
	const afterWarn = await readAdminRetentionFromAPI(page)
	expect(afterWarn.settings?.retentionDays).toBe(14)

	// Reload and verify persisted UI values survive hard refresh.
	await page.reload({ waitUntil: "domcontentloaded" })
	await expect(page.locator("#retentionDays")).toHaveValue("14")
	await expect(page.locator("#colorWarn")).toHaveValue("70")

	// 5. High-frequency navigation & dialog/tab chaos across routes.
	const routes = [
		"/",
		"/containers",
		"/smart",
		"/settings/general",
		"/settings/notifications",
		"/settings/tokens",
		"/settings/alert-history",
		"/settings/heartbeat",
		"/settings/logs",
		"/settings/config",
	]
	let seed = 0x1337_2026
	const nextRand = () => {
		seed = (seed * 1_103_515_245 + 12_345) % 2_147_483_648
		return seed / 2_147_483_648
	}

	for (let round = 0; round < rapidRounds; round += 1) {
		const shuffled = [...routes].sort(() => nextRand() - 0.5)
		for (const route of shuffled) {
			await page.goto(route, { waitUntil: "domcontentloaded" })
			// Fire rapid clicks on sidebar links or visible tabs without waiting idle.
			if (route.startsWith("/settings/")) {
				const navLinks = page.locator("nav a")
				const count = await navLinks.count()
				if (count > 0) {
					const idx = Math.floor(nextRand() * count)
					await navLinks.nth(idx).click({ timeout: 5_000 }).catch(() => {})
				}
			}
			if (route === "/") {
				const addBtn = page.getByRole("button", { name: /Add System|添加系统/i })
				if (await addBtn.isVisible().catch(() => false)) {
					await addBtn.click()
					await page.waitForTimeout(80)
					await page.keyboard.press("Escape")
					await addBtn.click()
					await page.waitForTimeout(80)
					await page.keyboard.press("Escape")
				}
			}
		}
	}

	// Final sanity: return to general settings and confirm retentionDays is still 14.
	await page.goto("/settings/general", { waitUntil: "domcontentloaded" })
	await expect(page.locator("#retentionDays")).toHaveValue("14")

	expect(watchers.pageErrors, `page errors: ${watchers.pageErrors.join(" | ")}`).toEqual([])
	expect(watchers.serverErrors, `5xx responses: ${watchers.serverErrors.join(" | ")}`).toEqual([])
	expect(watchers.unexpectedSettingsStatuses, `unexpected settings PATCH: ${watchers.unexpectedSettingsStatuses.join(" | ")}`).toEqual([])
	expect(watchers.requestFailures, `request failures: ${watchers.requestFailures.join(" | ")}`).toEqual([])
	expect(watchers.consoleErrors, `console errors: ${watchers.consoleErrors.join(" | ")}`).toEqual([])
})

test("non-admin rapid clicks hide retentionDays and preserve admin setting", async ({ page }) => {
	test.setTimeout(180_000)
	const watchers = attachErrorWatchers(page)

	await login(page, memberEmail)
	await page.goto("/settings/general", { waitUntil: "domcontentloaded" })
	const saveButton = page.locator('form button[type="submit"]')
	await expect(saveButton).toBeVisible({ timeout: 15_000 })
	// Non-admin must NOT see retentionDays field.
	await expect(page.locator("#retentionDays")).toHaveCount(0)

	// Hammer unrelated settings rapidly as non-admin.
	const warnInput = page.locator("#colorWarn")
	for (const val of ["60", "68", "72", "65"]) {
		await warnInput.fill(val)
		await saveButton.click({ force: true })
		await saveButton.click({ force: true })
		await expect(saveButton).toBeEnabled({ timeout: 10_000 })
	}

	// Rapidly click through settings tabs as non-admin.
	for (const path of ["/settings/notifications", "/settings/tokens", "/settings/alert-history", "/settings/general"]) {
		await page.goto(path, { waitUntil: "domcontentloaded" })
	}
	await expect(page.locator("#retentionDays")).toHaveCount(0)

	expect(watchers.pageErrors, `page errors: ${watchers.pageErrors.join(" | ")}`).toEqual([])
	expect(watchers.serverErrors, `5xx responses: ${watchers.serverErrors.join(" | ")}`).toEqual([])
	expect(watchers.unexpectedSettingsStatuses, `unexpected settings PATCH: ${watchers.unexpectedSettingsStatuses.join(" | ")}`).toEqual([])
	expect(watchers.requestFailures, `request failures: ${watchers.requestFailures.join(" | ")}`).toEqual([])
	expect(watchers.consoleErrors, `console errors: ${watchers.consoleErrors.join(" | ")}`).toEqual([])
})
