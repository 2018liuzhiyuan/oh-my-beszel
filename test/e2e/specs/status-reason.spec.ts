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
async function api(request: APIRequestContext, token: string, path: string, method = "GET", data?: object): Promise<unknown> {
	const response = await request.fetch(path, { method, headers: { Authorization: token }, data })
	expect(response.ok(), `${method} ${path}: ${await response.text()}`).toBeTruthy()
	return response.status() === 204 ? null : response.json()
}
function systemContainer(page: Page, system: string): Locator {
	return (page.viewportSize()?.width ?? 1280) < 640
		? page.locator(`a[data-system-id="${system}"]`).last().locator("..")
		: page.locator(`tr[data-system-id="${system}"]`)
}
async function login(page: Page) {
	const baseURL = process.env.BESZEL_E2E_BASE_URL
	if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090")) throw new Error("An isolated loopback Hub is required")
	await page.goto("/")
	const emailInput = page.locator('input[name="email"]')
	try {
		// package-mode hubs may be configured with auto-login, which skips the form
		await emailInput.waitFor({ state: "visible", timeout: 8_000 })
		await emailInput.fill(process.env.BESZEL_E2E_EMAIL ?? "status-reason-e2e@example.com")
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

for (const width of [1280, 375]) {
	test(`down reason surfaces on indicator, system page, and hub logs at ${width}px`, async ({ page, request }, testInfo) => {
		test.setTimeout(240_000)
		const pageErrors: string[] = []
		page.on("pageerror", error => pageErrors.push(error.message))
		await page.setViewportSize({ width, height: 900 })
		const { token, user } = await login(page)

		// Given: a system whose agent is unreachable, so real polling drives it down.
		const name = `reason-qa-${width}`
		const created = object(
			await api(request, token, "/api/collections/systems/records", "POST", {
				name,
				host: "127.0.0.1",
				port: "1",
				users: [user],
				status: "pending",
			})
		)
		const system = string(created.id)

		// Then: the record flips to down and stores the failure reason.
		let statusInfo = ""
		await expect
			.poll(
				async () => {
					const record = object(await api(request, token, `/api/collections/systems/records/${system}`))
					statusInfo = string(record.status_info ?? "")
					return string(record.status)
				},
				{ timeout: 90_000 }
			)
			.toBe("down")
		expect(statusInfo.length, "status_info should capture the connection error").toBeGreaterThan(0)

		// And: hovering the red status indicator explains the outage.
		await page.goto("/")
		await expect(systemContainer(page, system)).toBeVisible()
		const dot = systemContainer(page, system).locator("span.size-2").first()
		await dot.hover()
		await expect(page.getByText(statusInfo)).toBeVisible()
		await capture(page, `${width}-table-tooltip`)

		// And: the system page shows the reason without hovering.
		await page.goto(`/system/${name}`)
		await expect(page.getByText(statusInfo).first()).toBeVisible()
		await capture(page, `${width}-system-page`)

		// And: the admin hub-logs page lists the failure and its details. Wait
		// for the batched "System down" entry itself — not just any error —
		// before loading the page, which fetches once on mount.
		await expect
			.poll(
				async () => {
					const result = object(await api(request, token, "/api/beszel/hub-logs?level=8&q=System%20down"))
					if (!Array.isArray(result.entries)) return false
					return result.entries.some((entry: unknown) => string(object(entry).message).includes("System down"))
				},
				{ timeout: 30_000 }
			)
			.toBe(true)
		await page.goto("/settings/logs")
		await expect(page.getByText("System down").first()).toBeVisible()
		const downRow = page
			.getByText("System down", { exact: true })
			.first()
			.locator("xpath=ancestor::div[contains(@class,'rounded-md')][1]")
		await downRow.getByRole("button", { name: "显示详情" }).click()
		await expect(downRow.getByText(statusInfo).first()).toBeVisible()
		await page.getByRole("button", { name: "错误" }).click()
		await expect(page.getByText("System down").first()).toBeVisible()
		await page.getByLabel("过滤消息").or(page.locator('input[type="search"]')).first().fill("System down")
		await expect(page.getByText("System down").first()).toBeVisible()
		await capture(page, `${width}-hub-logs`)

		// Cleanup: remove the fixture system. Background fetches for a system
		// without details records reject with the generic 404 message; that is
		// pre-existing app noise on new-system pages, not a regression.
		await api(request, token, `/api/collections/systems/records/${system}`, "DELETE")
		const benignErrors = pageErrors.filter(error => error === "The requested resource wasn't found.")
		const criticalErrors = pageErrors.filter(error => error !== "The requested resource wasn't found.")
		await writeFile(
			`${process.env.BESZEL_E2E_OUTPUT_DIR}/${width}-summary.json`,
			JSON.stringify({ system, statusInfo, pageErrors, benignErrors: benignErrors.length }, null, 2)
		)
		expect(criticalErrors, "no uncaught page errors beyond known 404 noise").toEqual([])
	})
}
