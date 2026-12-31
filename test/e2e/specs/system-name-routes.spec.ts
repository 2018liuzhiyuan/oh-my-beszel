import { expect, test } from "@playwright/test"
import { api, demoNames, object, refreshDemo, seedDemo, string } from "./readme-demo"
import { checkSystemNameRoutes } from "./system-name-routes"

for (const width of [1280, 375]) {
	test(`Hostname URLs preserve identity through refresh and navigation at ${width}px`, async ({ page, request }) => {
		const baseURL = process.env.BESZEL_E2E_BASE_URL
		if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090"))
			throw new Error("An isolated loopback Hub is required")
		const errors: string[] = []
		page.on("pageerror", (error) => errors.push(error.message))
		page.on("response", (response) => {
			if (response.status() >= 500) errors.push(`${response.status()} ${response.url()}`)
		})
		page.on("console", (message) => {
			if (message.type() === "error" && !/401|404/.test(message.text())) errors.push(message.text())
		})
		await page.setViewportSize({ width, height: 900 })
		await page.goto("/")
		await page.locator('input[name="email"]').fill(process.env.BESZEL_E2E_EMAIL ?? "demo@example.com")
		await page.locator('input[name="password"]').fill(process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!")
		await page.locator("form button").click()
		await expect(page.locator('input[name="email"]')).not.toBeVisible()
		const auth = object(await page.evaluate(() => JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")))
		const demo = await seedDemo(
			request,
			string(object(auth.record).id),
			process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"
		)
		try {
			await refreshDemo(request, demo.token, demo.systems)
			await page.evaluate(() => localStorage.setItem("besz-displayMode", JSON.stringify("tabs")))
			await page.reload()
			await expect(page.getByRole("link", { name: demoNames[0], exact: true }).last()).toBeVisible()
			await checkSystemNameRoutes(page, request, demo.token, demo.systems)
			expect(errors).toEqual([])
		} finally {
			for (const id of demo.systems) await api(request, demo.token, `/api/collections/systems/records/${id}`, "DELETE")
		}
	})
}
