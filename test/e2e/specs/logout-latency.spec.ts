import { writeFile } from "node:fs/promises"
import { expect, test } from "@playwright/test"
import { api, demoNames, object, refreshDemo, seedDemo, string } from "./readme-demo"
import { measureLogoutBurst } from "./logout-latency"

const limitMs = 500
const cycles = 20

for (const width of [1280, 375]) {
	test(`Every logout finishes below 500ms under rapid clicks at ${width}px`, async ({ page, request }, testInfo) => {
		const baseURL = process.env.BESZEL_E2E_BASE_URL
		if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090"))
			throw new Error("An isolated loopback Hub is required")
		const errors: string[] = []
		page.on("pageerror", (error) => errors.push(error.message))
		const samples: ({ cycle: number; source: string } & Awaited<ReturnType<typeof measureLogoutBurst>>)[] = []
		const email = process.env.BESZEL_E2E_EMAIL ?? "demo@example.com"
		const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"
		await page.setViewportSize({ width, height: 900 })
		await page.goto("/")
		await page.evaluate(() => localStorage.setItem("lang", "en"))
		await page.reload()
		await page.locator('input[name="email"]').fill(email)
		await page.locator('input[name="password"]').fill(password)
		await page.locator("form button").click()
		await expect(page.locator('input[name="email"]')).not.toBeVisible()
		const auth = object(await page.evaluate(() => JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")))
		const demo = await seedDemo(request, string(object(auth.record).id), password)
		try {
			await refreshDemo(request, demo.token, demo.systems)
			for (let cycle = 0; cycle < cycles; cycle++) {
				const source = cycle % 2 === 0 ? "/" : `/system/${demoNames[0]}`
				await page.goto(source)
				await expect(page.getByRole("link", { name: "Home", exact: true })).toBeVisible()
				await page.waitForLoadState("networkidle")
				await page.getByRole("button", { name: width < 768 ? "Open Menu" : "User Actions", exact: true }).click()
				const logout = page.getByRole("menuitem", { name: "Log Out", exact: true })
				await expect(logout).toBeVisible()
				const measurement = await measureLogoutBurst(page, logout)
				const { elapsedMs } = measurement
				samples.push({ cycle: cycle + 1, source, ...measurement })
				expect.soft(elapsedMs, `cycle ${cycle + 1} from ${source}: ${elapsedMs.toFixed(1)}ms`).toBeLessThan(limitMs)
				expect(await page.evaluate(() => sessionStorage.getItem("lo"))).toBe("t")
				if (cycle + 1 < cycles) {
					await page.locator('input[name="email"]').fill(email)
					await page.locator('input[name="password"]').fill(password)
					await page.locator("form button").click()
					await expect(page.locator('input[name="email"]')).not.toBeVisible()
				}
			}
			expect(errors).toEqual([])
			await page.screenshot({ path: testInfo.outputPath("logged-out.png") })
		} finally {
			const durations = samples.map((sample) => sample.elapsedMs).sort((a, b) => a - b)
			const report = {
				width,
				limitMs,
				cycles,
				pointerClicksAtLogoutPositionPerCycle: 5,
				pointerHoldMs: 20,
				measurement:
					"First trusted pointerdown to cleared credentials and login form visible across two animation frames",
				completed: samples.length,
				maxMs: durations.at(-1),
				p95Ms: durations[Math.ceil(durations.length * 0.95) - 1],
				passed:
					samples.length === cycles && samples.every((sample) => sample.elapsedMs < limitMs) && errors.length === 0,
				samples,
				errors,
			}
			await writeFile(testInfo.outputPath("logout-latency.json"), JSON.stringify(report, null, 2))
			console.log(
				JSON.stringify({
					width,
					completed: report.completed,
					maxMs: report.maxMs,
					p95Ms: report.p95Ms,
					passed: report.passed,
				})
			)
			for (const id of demo.systems) await api(request, demo.token, `/api/collections/systems/records/${id}`, "DELETE")
		}
	})
}
