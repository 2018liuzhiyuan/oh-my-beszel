import { expect, test, type Locator, type Page } from "@playwright/test"

const email = process.env.BESZEL_E2E_EMAIL ?? "browser-e2e@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"
const outputDirectory = process.env.BESZEL_E2E_OUTPUT_DIR

if (!outputDirectory) {
	throw new Error("BESZEL_E2E_OUTPUT_DIR is required")
}

const settingsPaths = ["general", "notifications", "tokens", "alert-history", "heartbeat", "config"] as const
const visualRoutes = [
	{ name: "home", path: "/" },
	{ name: "containers", path: "/containers" },
	{ name: "smart", path: "/smart" },
	...settingsPaths.map((name) => ({ name: `settings-${name}`, path: `/settings/${name}` })),
] as const
const viewports = [
	{ name: "mobile-375", width: 375, height: 812 },
	{ name: "tablet-768", width: 768, height: 900 },
	{ name: "desktop-1280", width: 1280, height: 900 },
] as const
const themes = ["light", "dark"] as const

function monitorPage(page: Page, issues: string[]) {
	page.on("pageerror", (error) => issues.push(`pageerror: ${error.message}`))
	page.on("console", (message) => {
		if (message.type() === "error") {
			const text = message.text()
			const expectedAuthTransition = text.includes("status of 401 (Unauthorized)")
			const expectedFirstUserSettingsLookup = text.includes("get settings ClientResponseError 404:")
			if (!expectedAuthTransition && !expectedFirstUserSettingsLookup) {
				issues.push(`console: ${text}`)
			}
		}
	})
	page.on("response", (response) => {
		if (response.status() >= 500) {
			issues.push(`http ${response.status()}: ${response.url()}`)
		}
	})
}

async function useChineseLocale(page: Page) {
	await page.addInitScript(() => localStorage.setItem("lang", "zh-CN"))
}

async function authenticate(page: Page) {
	await page.goto("/")
	const homeLink = page.getByRole("link", { name: "Home" })
	if (await homeLink.isVisible()) {
		return
	}

	await page.locator('input[name="email"]').fill(email)
	await page.locator('input[name="password"]').fill(password)
	const confirmation = page.locator('input[name="passwordConfirm"]')
	if (await confirmation.isVisible()) {
		await confirmation.fill(password)
	}
	await page.locator("form button").click()
	await expect(homeLink).toBeVisible()
}

async function logOut(page: Page) {
	const desktopUserActions = page.getByRole("button", { name: "User Actions" })
	if (await desktopUserActions.isVisible()) {
		await desktopUserActions.click()
	} else {
		await page.getByRole("button", { name: "Open Menu" }).click()
	}
	await page.getByRole("menuitem", { name: /登出|退出|Log Out/ }).click()
	await expect(page.locator('input[name="email"]')).toBeVisible()
}

async function waitForStableRendering(page: Page) {
	await expect(page.locator("body")).toBeVisible()
	await page.evaluate(async () => {
		await document.fonts.ready
	})
}

async function expectHorizontallyVisible(locator: Locator, viewportWidth: number) {
	await expect(locator).toBeVisible()
	const box = await locator.boundingBox()
	expect(box).not.toBeNull()
	if (!box) return
	expect(box.x).toBeGreaterThanOrEqual(0)
	expect(box.x + box.width).toBeLessThanOrEqual(viewportWidth)
}

test.describe.serial("Linux Chromium operational coverage", () => {
	test("handles high-intensity navigation, controls, and repeated logout", async ({ page }) => {
		const issues: string[] = []
		monitorPage(page, issues)
		await useChineseLocale(page)
		await authenticate(page)

		for (let cycle = 0; cycle < 10; cycle += 1) {
			await page.getByRole("link", { name: "Containers" }).click()
			await expect(page).toHaveURL(/\/containers$/)
			await page.getByRole("link", { name: "S.M.A.R.T." }).click()
			await expect(page).toHaveURL(/\/smart$/)
			await page.getByRole("link", { name: "Settings" }).click()
			await expect(page).toHaveURL(/\/settings\/general$/)
			await page.getByRole("link", { name: "Home" }).click()
			await expect(page).toHaveURL(/\/$/)
		}

		for (let click = 0; click < 30; click += 1) {
			await page.getByRole("button", { name: /切换主题|Switch theme/ }).click()
		}

		for (let opening = 0; opening < 20; opening += 1) {
			await page.getByRole("button", { name: /搜索|Search/ }).click()
			await expect(page.locator("[cmdk-input]")).toBeVisible()
			await page.keyboard.press("Escape")
			await expect(page.locator("[cmdk-input]")).toBeHidden()
		}

		for (let switchCount = 0; switchCount < 12; switchCount += 1) {
			await page.getByRole("button", { name: /语言|Language/ }).click()
			const language = switchCount % 2 === 0 ? "English" : "简体中文"
			await page.getByRole("menuitem", { name: new RegExp(language) }).click()
		}

		await page.getByRole("link", { name: "Settings" }).click()
		for (const settingsPath of settingsPaths) {
			await page.locator(`nav a[href="/settings/${settingsPath}"]`).click()
			await expect(page).toHaveURL(new RegExp(`/settings/${settingsPath}$`))
		}

		for (let logoutCycle = 0; logoutCycle < 8; logoutCycle += 1) {
			await logOut(page)
			await authenticate(page)
		}

		await expect(issues).toEqual([])
	})

	test("captures every key page at mobile, tablet, and desktop widths", async ({ page }) => {
		const issues: string[] = []
		monitorPage(page, issues)
		await useChineseLocale(page)

		for (const viewport of viewports) {
			for (const theme of themes) {
				await page.setViewportSize({ width: viewport.width, height: viewport.height })
				await page.goto("/")
				await page.evaluate((nextTheme) => localStorage.setItem("ui-theme", nextTheme), theme)
				await page.reload()
				await waitForStableRendering(page)
				await page.screenshot({
					path: `${outputDirectory}/screenshots/${theme}-${viewport.name}-login.png`,
					fullPage: true,
					animations: "disabled",
				})
				await authenticate(page)

				for (const route of visualRoutes) {
					await page.goto(route.path)
					await waitForStableRendering(page)
					if (route.name === "settings-tokens") {
						await expectHorizontallyVisible(page.locator("thead").getByText("指纹", { exact: true }), viewport.width)
					}
					if (["containers", "smart", "settings-alert-history"].includes(route.name)) {
						await expectHorizontallyVisible(page.locator("tbody span").getByText("无结果。", { exact: true }), viewport.width)
					}
					const layoutWidth = await page.evaluate(() =>
						Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)
					)
					await expect(layoutWidth).toBeLessThanOrEqual(viewport.width)
					await page.screenshot({
						path: `${outputDirectory}/screenshots/${theme}-${viewport.name}-${route.name}.png`,
						fullPage: true,
						animations: "disabled",
					})
				}

				await logOut(page)
			}
		}

		await expect(issues).toEqual([])
	})
})
