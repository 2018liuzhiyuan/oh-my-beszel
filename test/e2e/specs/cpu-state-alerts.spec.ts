import { writeFile } from "node:fs/promises"
import { expect, type APIRequestContext, type Locator, type Page, test } from "@playwright/test"

const names = ["CPUIOWait", "CPUSteal"] as const
const labels = ["CPU I/O 等待", "CPU 窃取时间"] as const
type Alert = { readonly id: string; readonly name: string; readonly system: string; readonly value: number; readonly min: number; readonly triggered: boolean }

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
async function alerts(request: APIRequestContext, token: string): Promise<readonly Alert[]> {
	const result = object(await api(request, token, "/api/collections/alerts/records?perPage=100"))
	if (!Array.isArray(result.items)) throw new Error("Missing alert items")
	return result.items.map((item: unknown) => {
		const value = object(item)
		if (typeof value.value !== "number" || typeof value.min !== "number" || typeof value.triggered !== "boolean") throw new Error("Invalid alert data")
		return { id: string(value.id), name: string(value.name), system: string(value.system), value: value.value, min: value.min, triggered: value.triggered }
	})
}
function card(page: Page, label: string): Locator {
	return page.getByRole("dialog").locator("div.rounded-lg").filter({ has: page.getByText(label, { exact: true }) })
}
function systemButton(page: Page, system: string, label: string) {
	const container = (page.viewportSize()?.width ?? 1280) < 640
		? page.locator(`a[data-system-id="${system}"]`).last().locator("..")
		: page.locator(`tr[data-system-id="${system}"]`)
	return container.getByRole("button", { name: label, exact: true })
}
async function openAlerts(page: Page, system: string) {
	await page.goto("/")
	await expect.poll(() => systemButton(page, system, "警报").evaluate(element => Boolean(element.closest(".opacity-50")))).toBe(true)
	await expect(systemButton(page, system, "警报").locator("svg.fill-primary")).toBeVisible()
	await systemButton(page, system, "警报").click()
	await expect(page.getByRole("dialog")).toBeVisible()
}
async function capture(page: Page, label: string) {
	await page.evaluate(() => document.fonts.ready)
	const dialog = page.getByRole("dialog")
	if (await dialog.count()) {
		await dialog.evaluate(async element => {
			await Promise.all(element.getAnimations({ subtree: true }).map(animation => animation.finished))
		})
		const cpuCards = card(page, labels[0]).or(card(page, labels[1])).or(card(page, "CPU I/O Wait")).or(card(page, "CPU Steal Time"))
		await expect(cpuCards).toHaveCount(2)
		const metrics = await cpuCards.evaluateAll(elements => elements.map(element => {
			const bounds = element.getBoundingClientRect()
			return { left: bounds.left, right: bounds.right, viewport: innerWidth, scrollWidth: element.scrollWidth, clientWidth: element.clientWidth }
		}))
		await writeFile(`${process.env.BESZEL_E2E_OUTPUT_DIR}/${label}.json`, JSON.stringify({ cpuCards: metrics, dialog: await dialog.evaluate(element => ({ scrollWidth: element.scrollWidth, clientWidth: element.clientWidth })) }, null, 2))
		for (const metric of metrics) {
			expect(metric.scrollWidth).toBeLessThanOrEqual(metric.clientWidth + 1)
			expect(metric.left).toBeGreaterThanOrEqual(0)
			expect(metric.right).toBeLessThanOrEqual(metric.viewport + 1)
		}
	}
	await page.screenshot({ path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/${label}.png`, animations: "disabled" })
}

for (const width of [1280, 375]) {
	test(`CPU alert lifecycle persists and remains independent at ${width}px`, async ({ page, request }, testInfo) => {
		test.setTimeout(240_000)
		const pageErrors: string[] = []
		page.on("pageerror", error => pageErrors.push(error.message))
		// Given: an isolated Hub, a real authenticated user, and two disconnected fixture systems.
		const baseURL = process.env.BESZEL_E2E_BASE_URL
		if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090")) throw new Error("An isolated loopback Hub is required")
		await page.setViewportSize({ width, height: 900 })
		await page.goto("/")
		await page.locator('input[name="email"]').fill(process.env.BESZEL_E2E_EMAIL ?? "cpu-alert-e2e@example.com")
		await page.locator('input[name="password"]').fill(process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!")
		await page.locator("form button").click()
		await expect(page.locator('input[name="email"]')).not.toBeVisible()
		const auth = object(await page.evaluate(() => JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")))
		const token = string(auth.token)
		const user = string(object(auth.record).id)
		const systems: string[] = []
		for (const index of [1, 2]) {
			const created = object(await api(request, token, "/api/collections/systems/records", "POST", { name: `CPU-QA-${width}-${index}`, host: "127.0.0.1", port: "1", users: [user] }))
			const id = string(created.id)
			const paused = object(await api(request, token, `/api/collections/systems/records/${id}`, "PATCH", { status: "paused" }))
			expect(paused.status).toBe("paused")
			systems.push(id)
		}
		const first = systems[0]
		if (!first) throw new Error("Missing first fixture system")
		await api(request, token, "/api/beszel/user-alerts", "POST", { name: "GpuMemoryFree", systems: [first], value: 24, min: 3, overwrite: true })
		const gpuBefore = (await alerts(request, token)).find(alert => alert.name === "GpuMemoryFree" && alert.system === first)
		await openAlerts(page, first)
		for (const label of labels) await expect(card(page, label).getByRole("switch")).not.toBeChecked()
		await capture(page, `${width}-zh-disabled`)

		// When: both new alert types are enabled and their threshold/duration edited through the UI.
		for (const [index, name] of names.entries()) {
			const label = labels[index]
			if (!label) throw new Error("Missing alert label")
			const current = card(page, label)
			await current.getByRole("switch").click()
			await expect.poll(async () => (await alerts(request, token)).some(alert => alert.name === name && alert.system === first)).toBe(true)
			await current.getByRole("spinbutton").nth(0).fill("31")
			await current.getByRole("spinbutton").nth(1).fill("2")
			await expect.poll(async () => (await alerts(request, token)).find(alert => alert.name === name && alert.system === first)).toMatchObject({ value: 31, min: 2 })
		}
		await card(page, labels[0]).scrollIntoViewIfNeeded()
		await capture(page, `${width}-zh-enabled`)
		await page.reload()
		await openAlerts(page, first)
		for (const label of labels) {
			await expect(card(page, label).getByRole("switch")).toBeChecked()
			await expect(card(page, label).getByRole("spinbutton").nth(0)).toHaveValue("31")
			await expect(card(page, label).getByRole("spinbutton").nth(1)).toHaveValue("2")
		}
		await card(page, labels[0]).scrollIntoViewIfNeeded()
		await capture(page, `${width}-zh-persisted`)

		// Then: disabling either type persists without changing its sibling or existing GPU alert.
		for (const [index, name] of names.entries()) {
			const label = labels[index]
			if (!label) throw new Error("Missing alert label")
			await card(page, label).getByRole("switch").click()
			await expect.poll(async () => (await alerts(request, token)).filter(alert => alert.name === name && alert.system === first)).toHaveLength(0)
		}
		await page.reload()
		await openAlerts(page, first)
		for (const label of labels) await expect(card(page, label).getByRole("switch")).not.toBeChecked()
		await capture(page, `${width}-zh-disabled-persisted`)
		await page.getByRole("tab", { name: "所有客户端" }).click()
		await page.getByRole("checkbox").check()
		for (const [index, name] of names.entries()) {
			const label = labels[index]
			if (!label) throw new Error("Missing alert label")
			await card(page, label).getByRole("switch").click()
			await expect.poll(async () => (await alerts(request, token)).filter(alert => alert.name === name && systems.includes(alert.system)).length).toBe(2)
			await card(page, label).getByRole("spinbutton").nth(0).fill("42")
			await card(page, label).getByRole("spinbutton").nth(1).fill("4")
			await expect.poll(async () => (await alerts(request, token)).filter(alert => alert.name === name && systems.includes(alert.system)).map(alert => [alert.value, alert.min])).toEqual([[42, 4], [42, 4]])
		}
		await card(page, labels[0]).scrollIntoViewIfNeeded()
		await capture(page, `${width}-zh-global`)
		expect((await alerts(request, token)).find(alert => alert.name === "GpuMemoryFree" && alert.system === first)).toEqual(gpuBefore)
		await openAlerts(page, systems[1] ?? first)
		for (const label of labels) await expect(card(page, label).getByRole("spinbutton").nth(0)).toHaveValue("42")
		await card(page, labels[0]).scrollIntoViewIfNeeded()
		await capture(page, `${width}-zh-second-system`)

		// Display fixtures only: API-seeded triggered flags do not simulate metric collection or delivery.
		for (const alert of await alerts(request, token)) {
			if (alert.system === first && (alert.name === "CPUIOWait" || alert.name === "CPUSteal" || alert.name === "GpuMemoryFree")) {
				await api(request, token, `/api/collections/alerts/records/${alert.id}`, "PATCH", { triggered: true })
			}
		}
		await page.goto("/")
		const active = page.getByRole("alert")
		await expect(active.filter({ hasText: labels[0] })).toHaveCount(1)
		await expect(active.filter({ hasText: labels[1] })).toHaveCount(1)
		await expect(active).toHaveCount(3)
		await capture(page, `${width}-zh-active-display-fixtures`)
		await active.filter({ hasText: labels[0] }).getByRole("button").click()
		await expect(active.filter({ hasText: labels[0] })).toHaveCount(0)
		await expect(active.filter({ hasText: labels[1] })).toHaveCount(1)
		await expect(active).toHaveCount(2)
		await capture(page, `${width}-zh-single-dismissed`)
		await page.reload()
		await expect(active.filter({ hasText: labels[0] })).toHaveCount(0)
		await expect(active.filter({ hasText: labels[1] })).toHaveCount(1)
		await active.filter({ hasText: labels[1] }).getByRole("button").click()
		await expect(active).toHaveCount(1)
		await capture(page, `${width}-zh-both-dismissed-gpu-remains`)
		await page.evaluate(() => localStorage.setItem("lang", "en"))
		await page.reload()
		await systemButton(page, first, "Alerts").click()
		await expect(card(page, "CPU I/O Wait")).toBeVisible()
		await expect(card(page, "CPU Steal Time")).toBeVisible()
		await card(page, "CPU I/O Wait").scrollIntoViewIfNeeded()
		await capture(page, `${width}-en-names`)
		expect(pageErrors).toEqual([])
		await testInfo.attach("persisted-alerts", { body: JSON.stringify(await alerts(request, token), null, 2), contentType: "application/json" })
		await page.keyboard.press("Escape")
		for (const system of systems) await api(request, token, `/api/collections/systems/records/${system}`, "DELETE")
	})
}










