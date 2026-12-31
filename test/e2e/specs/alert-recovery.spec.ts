import { expect, test } from "@playwright/test"

const baseUrl = process.env.BESZEL_E2E_BASE_URL!
const email = process.env.BESZEL_E2E_EMAIL!
const password = process.env.BESZEL_E2E_PASSWORD!
const resolveAlertId = process.env.BESZEL_E2E_RESOLVE_ALERT_ID!
const resolveSystemName = process.env.BESZEL_E2E_RESOLVE_SYSTEM_NAME!

test("active alerts only show valid alerts and clear live via SSE", async ({ page, request }) => {
	await page.goto(baseUrl)
	await page.locator('input[type="email"], input[name="email"]').fill(email)
	await page.locator('input[type="password"], input[name="password"]').fill(password)
	await page.locator("form button").click()

	// Wait for the Alerts card to render valid alerts.
	const alertCards = page.locator('[role="alert"]')
	await expect(alertCards).toHaveCount(2, { timeout: 15_000 })
	await expect(page.locator('[role="alert"]', { hasText: "ui-valid-down" })).toBeVisible()
	await expect(page.locator('[role="alert"]', { hasText: resolveSystemName })).toBeVisible()

	// Contradictory/stale alerts must stay hidden.
	await expect(page.locator('[role="alert"]', { hasText: "ui-stale-up" })).toHaveCount(0)
	await expect(page.locator('[role="alert"]', { hasText: "ui-stale-pending" })).toHaveCount(0)
	await expect(page.locator('[role="alert"]', { hasText: "ui-paused-cpu" })).toHaveCount(0)

	// Resolve the valid CPU alert via API; SSE should remove it without reload.
	const authResp = await request.post(`${baseUrl}/api/collections/users/auth-with-password`, {
		data: { identity: email, password },
	})
	expect(authResp.ok()).toBeTruthy()
	const { token } = await authResp.json()
	const patchResp = await request.patch(`${baseUrl}/api/collections/alerts/records/${resolveAlertId}`, {
		headers: { Authorization: token },
		data: { triggered: false },
	})
	expect(patchResp.ok()).toBeTruthy()

	await expect(page.locator('[role="alert"]', { hasText: resolveSystemName })).toHaveCount(0, { timeout: 10_000 })
	await expect(page.locator('[role="alert"]', { hasText: "ui-valid-down" })).toBeVisible()
})
