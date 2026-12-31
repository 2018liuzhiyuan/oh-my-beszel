import { expect, type Locator, type Page } from "@playwright/test"

export async function measureLogoutBurst(page: Page, logout: Locator) {
	await logout.evaluate((element) => {
		delete document.documentElement.dataset.logoutLatencyMs
		let pointerdowns = 0
		let targetHits = 0
		let firstPointerdown = 0
		const recordPointerdown = (event: PointerEvent) => {
			if (!event.isTrusted) return
			const now = performance.now()
			if (pointerdowns === 0) firstPointerdown = now
			pointerdowns++
			if (event.target instanceof Node && element.contains(event.target)) targetHits++
			document.documentElement.dataset.logoutPointerdowns = String(pointerdowns)
			document.documentElement.dataset.logoutTargetHits = String(targetHits)
			document.documentElement.dataset.logoutBurstSpanMs = String(now - firstPointerdown)
			if (pointerdowns === 5) document.removeEventListener("pointerdown", recordPointerdown, true)
		}
		document.addEventListener("pointerdown", recordPointerdown, true)
		element.addEventListener(
			"pointerdown",
			() => {
				const started = performance.now()
				let finished = false
				const complete = () => {
					if (finished) return
					finished = true
					document.documentElement.dataset.logoutLatencyMs = String(performance.now() - started)
				}
				const ready = () => {
					const email = document.querySelector<HTMLInputElement>('input[name="email"]')
					const password = document.querySelector<HTMLInputElement>('input[name="password"]')
					const auth: unknown = JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")
					const cleared = auth === null || (typeof auth === "object" && "token" in auth && auth.token === "")
					return (
						cleared &&
						email?.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) &&
						password?.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true }) &&
						!email.disabled &&
						!password.disabled
					)
				}
				const deadline = window.setTimeout(complete, 2000)
				const observe = () => {
					if (finished) return
					if (ready()) {
						requestAnimationFrame(() => {
							if (ready()) {
								window.clearTimeout(deadline)
								complete()
							} else requestAnimationFrame(observe)
						})
					} else requestAnimationFrame(observe)
				}
				requestAnimationFrame(observe)
			},
			{ capture: true, once: true }
		)
	})
	const box = await logout.boundingBox()
	if (!box) throw new Error("Logout menu item must be visible")
	for (let click = 0; click < 5; click++) {
		await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2, { delay: 20 })
	}
	await expect
		.poll(() => page.evaluate(() => document.documentElement.dataset.logoutLatencyMs), { timeout: 3000 })
		.toBeDefined()
	const measurement = await page.evaluate(() => ({
		elapsedMs: Number(document.documentElement.dataset.logoutLatencyMs),
		pointerdowns: Number(document.documentElement.dataset.logoutPointerdowns),
		logoutTargetHits: Number(document.documentElement.dataset.logoutTargetHits),
		burstSpanMs: Number(document.documentElement.dataset.logoutBurstSpanMs),
	}))
	expect(measurement.pointerdowns).toBe(5)
	expect(measurement.logoutTargetHits).toBeGreaterThanOrEqual(1)
	expect(measurement.burstSpanMs, "Five repeated clicks must arrive within 500ms").toBeLessThan(500)
	await expect(page.locator('input[name="email"]')).toBeVisible()
	await expect(page.locator('input[name="password"]')).toBeVisible()
	expect(
		await page.evaluate(() => {
			const auth: unknown = JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")
			return auth === null || (typeof auth === "object" && "token" in auth && auth.token === "")
		})
	).toBe(true)
	return measurement
}
