import { expect, test } from "@playwright/test"

test("deployed systems table stays balanced at responsive widths", async ({ page }, testInfo) => {
	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.removeItem("besz-systemsTableColumnSizingV1")
	})
	await page.goto("/")
	const tableHeader = page.locator("thead th[data-column-id]").first()
	const emailInput = page.locator('input[name="email"]')
	await expect(tableHeader.or(emailInput)).toBeVisible()
	if (await emailInput.isVisible()) {
		const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"
		await emailInput.fill(process.env.BESZEL_E2E_EMAIL ?? "browser-e2e@example.com")
		await page.locator('input[name="password"]').fill(password)
		const confirmation = page.locator('input[name="passwordConfirm"]')
		if (await confirmation.isVisible()) await confirmation.fill(password)
		await page.locator("form button").click()
	}
	await expect.poll(() => page.locator("thead th[data-column-id]").count()).toBeGreaterThan(3)

	for (const width of [2048, 1280, 768, 375] as const) {
		await page.setViewportSize({ width, height: 900 })
		await expect(async () => {
			const layout = await page.evaluate(() => {
				const table = document.querySelector<HTMLTableElement>("table")
				const scrollOwner = table?.parentElement?.parentElement
				const system = document.querySelector<HTMLElement>('thead th[data-column-id="system"]')
				const actions = document.querySelector<HTMLElement>('thead th[data-column-id="actions"]')
				if (!table || !scrollOwner || !system || !actions) throw new Error("Missing systems table layout")
				const tableRect = table.getBoundingClientRect()
				const systemRect = system.getBoundingClientRect()
				const actionsRect = actions.getBoundingClientRect()
				return {
					tableWidth: tableRect.width,
					tableRight: tableRect.right,
					clientWidth: scrollOwner.clientWidth,
					scrollWidth: scrollOwner.scrollWidth,
					systemWidth: systemRect.width,
					actionsWidth: actionsRect.width,
					actionsRight: actionsRect.right,
				}
			})

			expect(layout.actionsWidth).toBe(80)
			if (width >= 1280) {
				expect(Math.abs(layout.tableWidth - layout.clientWidth)).toBeLessThanOrEqual(2)
				expect(layout.systemWidth / layout.tableWidth).toBeLessThan(0.2)
				expect(Math.abs(layout.actionsRight - layout.tableRight)).toBeLessThanOrEqual(1)
			} else {
				expect(layout.scrollWidth).toBeGreaterThan(layout.clientWidth)
			}

			console.log(JSON.stringify({ viewport: width, ...layout }))
		}).toPass({ timeout: 15_000 })
		await page.screenshot({
			path: testInfo.outputPath(`deployed-systems-table-${width}.png`),
			fullPage: true,
			animations: "disabled",
		})
	}
})
