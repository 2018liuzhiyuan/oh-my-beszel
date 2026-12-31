import { expect, test } from "@playwright/test"

// Exercises the HubHealth bridge: while the page is open, a hub that stops
// responding must be surfaced, and recovery must clear the banner. The outage
// is simulated by aborting /api/health requests — the browser cannot load the
// app at all once the hub is truly dead, so the component's failure handling
// is driven at the network boundary instead.
test("hub outage banner appears and recovery clears it", async ({ page }) => {
	const baseURL = process.env.BESZEL_E2E_BASE_URL
	if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090")) {
		throw new Error("An isolated loopback Hub is required")
	}
	test.setTimeout(300_000)

	await page.goto("/")
	// baseline: the app is reachable and no banner shows shortly after load
	await page.waitForTimeout(3_000)
	await expect(page.getByTestId("hub-health-banner")).toHaveCount(0)

	// simulate the hub going unreachable; probes run every 20s and the banner
	// appears after two consecutive failures
	await page.route("**/api/health", (route) => route.abort("connectionfailed"))
	await expect(page.getByTestId("hub-health-banner")).toBeVisible({ timeout: 90_000 })
	await page.evaluate(() => document.fonts.ready)
	await page.screenshot({
		path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/hub-health-disconnected.png`,
		animations: "disabled",
	})

	// the hub comes back; the next successful probe clears the banner
	await page.unroute("**/api/health")
	await expect(page.getByTestId("hub-health-banner")).toHaveCount(0, { timeout: 90_000 })
	await page.screenshot({
		path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/hub-health-recovered.png`,
		animations: "disabled",
	})
})
