import { expect, test, type Page } from "@playwright/test"

const email = process.env.BESZEL_E2E_EMAIL ?? "browser-e2e@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"
const systemName = process.env.BESZEL_E2E_SYSTEM_NAME ?? "gpu-node-a"

function requiredEnvironment(name: string): string {
	const value = process.env[name]
	if (!value) throw new Error(`${name} is required for live monitoring coverage`)
	return value
}

async function useChineseLocale(page: Page) {
	await page.addInitScript(() => localStorage.setItem("lang", "zh-CN"))
}

async function authenticate(page: Page) {
	await page.goto("/")
	const homeLink = page.getByRole("link", { name: "Home" })
	if (await homeLink.isVisible()) return

	await page.locator('input[name="email"]').fill(email)
	await page.locator('input[name="password"]').fill(password)
	const confirmation = page.locator('input[name="passwordConfirm"]')
	if (await confirmation.isVisible()) await confirmation.fill(password)
	await page.locator("form button").click()
	await expect(homeLink).toBeVisible()
}

function watchRuntimeFailures(page: Page, issues: string[]) {
	page.on("pageerror", (error) => issues.push(`pageerror: ${error.message}`))
	page.on("console", (message) => {
		if (message.type() !== "error") return
		const text = message.text()
		const expectedAuthTransition = text.includes("status of 401 (Unauthorized)")
		const expectedFirstUserSettingsLookup = text.includes("get settings ClientResponseError 404:")
		if (!expectedAuthTransition && !expectedFirstUserSettingsLookup) issues.push(`console: ${text}`)
	})
	page.on("response", (response) => {
		if (response.status() >= 500) issues.push(`http ${response.status()}: ${response.url()}`)
	})
}

async function enablePermanentUniversalToken(page: Page, universalToken: string) {
	return page.evaluate(async (token) => {
		const storedAuth = localStorage.getItem("pocketbase_auth")
		if (!storedAuth) return { ok: false, status: 0 }
		const parsedAuth: unknown = JSON.parse(storedAuth)
		if (parsedAuth === null || typeof parsedAuth !== "object") return { ok: false, status: 0 }
		const authorization = Reflect.get(parsedAuth, "token")
		if (typeof authorization !== "string") return { ok: false, status: 0 }
		const url = new URL("/api/beszel/universal-token", location.origin)
		url.searchParams.set("enable", "1")
		url.searchParams.set("permanent", "1")
		url.searchParams.set("token", token)
		const response = await fetch(url, { headers: { Authorization: authorization } })
		return { ok: response.ok, status: response.status }
	}, universalToken)
}

async function waitForAllCharts(page: Page) {
	const chartHeadings = page.locator("h3")
	const headingCount = await chartHeadings.count()
	for (let index = 0; index < headingCount; index += 1) {
		await chartHeadings.nth(index).scrollIntoViewIfNeeded()
	}
	await expect(page.locator("svg.animate-spin:visible")).toHaveCount(0, { timeout: 60_000 })
	await page.evaluate(() => window.scrollTo({ top: 0, behavior: "instant" }))
}

test("adds the remote Linux server and renders live CPU, memory, disk, network, and GPU metrics", async ({ page }) => {
	test.setTimeout(180_000)
	test.skip(!process.env.BESZEL_E2E_UNIVERSAL_TOKEN, "requires the two-host remote live monitoring runner")
	const outputDirectory = requiredEnvironment("BESZEL_E2E_OUTPUT_DIR")
	const universalToken = requiredEnvironment("BESZEL_E2E_UNIVERSAL_TOKEN")
	const issues: string[] = []

	watchRuntimeFailures(page, issues)
	await useChineseLocale(page)
	await authenticate(page)

	const tokenResponse = await enablePermanentUniversalToken(page, universalToken)
	expect(tokenResponse).toEqual({ ok: true, status: 200 })
	await page.goto("/settings/tokens")
	await expect(page.getByRole("heading", { name: "通用令牌", exact: true })).toBeVisible()
	await expect(page.getByRole("switch")).toBeChecked()
	await expect(page.getByRole("tab", { name: "永久", exact: true })).toHaveAttribute("data-state", "active")

	await page.goto("/")
	const systemLink = page.getByRole("link", { name: systemName, exact: true }).first()
	await expect(systemLink).toBeVisible({ timeout: 90_000 })
	const row = page.locator("tbody tr").filter({ has: systemLink })
	await expect.poll(() => row.getByRole("meter").count(), { timeout: 60_000 }).toBeGreaterThanOrEqual(3)
	const zeroMeterDimensions = await row.locator('[role="meter"][aria-valuenow="0"]').evaluateAll((meters) =>
		meters.map((meter) => ({
			trackWidth: meter.getBoundingClientRect().width,
			fillWidth: meter.firstElementChild?.getBoundingClientRect().width ?? -1,
		})),
	)
	expect(zeroMeterDimensions.length).toBeGreaterThanOrEqual(2)
	for (const { trackWidth, fillWidth } of zeroMeterDimensions) {
		expect(trackWidth).toBeGreaterThan(0)
		expect(fillWidth).toBe(0)
	}
	await page.screenshot({ path: `${outputDirectory}/screenshots/live-home-desktop.png`, fullPage: true })
	await page.evaluate(() => localStorage.setItem("ui-theme", "dark"))
	await page.reload()
	await expect(page.locator("html")).toHaveClass(/dark/)
	await expect(systemLink).toBeVisible()
	await page.screenshot({ path: `${outputDirectory}/screenshots/live-home-dark-desktop.png`, fullPage: true })

	await systemLink.click()
	await expect(page.getByRole("heading", { name: systemName })).toBeVisible()
	await expect(page.getByText("在线", { exact: true })).toBeVisible()
	for (const chartName of ["CPU 使用率", "内存使用率", "磁盘使用", "带宽", "GPU 使用率", "GPU 显存"]) {
		await expect(page.locator("h3").filter({ hasText: chartName })).toBeVisible({ timeout: 60_000 })
	}
	await expect(page.locator("h3").filter({ hasText: /A800-SXM4-80GB 0 使用/ })).toBeVisible()
	await expect(page.locator("h3").filter({ hasText: /A800-SXM4-80GB \d+ 使用/ })).toHaveCount(8)
	await waitForAllCharts(page)
	await page.screenshot({ path: `${outputDirectory}/screenshots/live-system-desktop.png`, fullPage: true })

	await page.setViewportSize({ width: 375, height: 812 })
	await expect(page.locator("h3").filter({ hasText: "GPU 使用率" })).toBeVisible()
	await waitForAllCharts(page)
	const layoutWidth = await page.evaluate(() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth))
	expect(layoutWidth).toBeLessThanOrEqual(375)
	await page.screenshot({ path: `${outputDirectory}/screenshots/live-system-mobile.png`, fullPage: true })
	await expect(issues).toEqual([])
})
