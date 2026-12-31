import { createHash } from "node:crypto"
import { mkdir, readFile, writeFile } from "node:fs/promises"
import { resolve } from "node:path"
import { expect, type Page, test } from "@playwright/test"
import { demoNames, object, refreshDemo, seedDemo, string } from "./readme-demo"

const assets = process.env.BESZEL_README_ASSETS_DIR ?? resolve(import.meta.dirname, "../../../docs/assets/screenshots")
const captures: object[] = []

async function capture(page: Page, name: string) {
	await page.mouse.move(0, 0)
	await page.evaluate(() => document.fonts.ready)
	await page.evaluate(async () => {
		await Promise.all(
			document
				.getAnimations()
				.filter((animation) => animation.effect?.getComputedTiming().iterations !== Infinity)
				.map((animation) => animation.finished)
		)
	})
	const text = await page.locator("body").innerText()
	if (name.endsWith("-en")) {
		await expect(page.locator("html")).toHaveAttribute("lang", "en")
		expect(text).not.toMatch(/[\u3400-\u9fff]/)
	}
	expect(text).not.toMatch(/[A-Za-z]:\\(?:Users|Desktop|Downloads|Documents)\\|\/(?:home|Users)\/|ssh-ed25519|PRIVATE KEY|eyJhbGci/)
	for (const address of text.match(/\b(?:\d{1,3}\.){3}\d{1,3}\b/g) ?? []) {
		expect(address).toMatch(/^192\.0\.2\./)
	}
	const bounds = await page.evaluate(() => ({
		viewport: innerWidth,
		width: document.documentElement.scrollWidth,
	}))
	expect(bounds.width).toBeLessThanOrEqual(bounds.viewport)
	const path = resolve(assets, `${name}.png`)
	const curves = await page
		.locator("path.recharts-area-curve[d], path.recharts-line-curve[d]")
		.evaluateAll((elements) =>
			elements
				.filter((element) => {
					const bounds = element.getBoundingClientRect()
					return element.checkVisibility() && bounds.top < innerHeight && bounds.bottom > 0
				})
				.map((element) => ({
					width: element.getBoundingClientRect().width,
					commands: (element.getAttribute("d") ?? "").length,
				}))
		)
	if (name.includes("history")) {
		expect(curves.length).toBeGreaterThanOrEqual(4)
		for (const curve of curves) expect(curve.width).toBeGreaterThan(300)
	}
	await page.screenshot({
		path,
		animations: "disabled",
		fullPage: name === "overview-mobile",
	})
	captures.push({
		name,
		viewport: page.viewportSize(),
		sha256: createHash("sha256")
			.update(await readFile(path))
			.digest("hex"),
		bounds,
		curves,
		text,
	})
}

test("README screenshots show isolated demonstration data and the fork repository link", async ({ page, request }) => {
	test.setTimeout(240_000)
	const baseURL = process.env.BESZEL_E2E_BASE_URL
	if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090"))
		throw new Error("An isolated loopback Hub is required")
	const pageErrors: string[] = []
	const serverErrors: string[] = []
	const consoleErrors: string[] = []
	page.on("pageerror", (error) => pageErrors.push(error.message))
	page.on("response", (response) => {
		if (response.status() >= 500) serverErrors.push(`${response.status()} ${response.url()}`)
	})
	page.on("console", (message) => {
		if (message.type() === "error" && !/401|404/.test(message.text())) consoleErrors.push(message.text())
	})
	await mkdir(assets, { recursive: true })
	await page.setViewportSize({ width: 1580, height: 720 })
	await page.goto("/")
	await page.evaluate(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("ui-theme", "light")
		localStorage.setItem("besz-displayMode", JSON.stringify("tabs"))
	})
	await page.reload()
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
	const first = demo.systems[0]
	if (!first) throw new Error("Missing demo system")
	await refreshDemo(request, demo.token, demo.systems)
	await page.reload()
	await expect(page.locator("tr[data-system-id]")).toHaveCount(demoNames.length)
	await expect(page.getByRole("link", { name: "Home", exact: true })).toHaveText("oh-my-beszel")
	await expect(page.locator('a[href*="/releases"]')).toHaveCount(0)
	await expect(page.getByRole("link", { name: "GitHub", exact: true })).toHaveAttribute(
		"href",
		"https://github.com/2018liuzhiyuan/oh-my-beszel"
	)
	await capture(page, "overview-light")
	await page.evaluate(() => localStorage.setItem("ui-theme", "dark"))
	await page.reload()
	await expect(page.locator("html")).toHaveClass(/dark/)
	await expect(page.locator("tr[data-system-id]")).toHaveCount(demoNames.length)
	await capture(page, "overview-dark")
	for (const locale of ["zh-CN", "en"] as const) {
		const suffix = locale === "en" ? "-en" : ""
		await page.evaluate((language) => localStorage.setItem("lang", language), locale)
		await page.evaluate(() => localStorage.setItem("ui-theme", "light"))
		await refreshDemo(request, demo.token, demo.systems)
		await page.setViewportSize({ width: 1580, height: 960 })
		await page.goto(`/system/${first}`)
		await expect(page.getByRole("heading", { name: demoNames[0], exact: true })).toBeVisible()
		await expect.poll(() => page.locator("path.recharts-area-curve").count()).toBeGreaterThanOrEqual(4)
		await capture(page, `system-history${suffix}`)
		await page.getByRole("tab", { name: "GPU", exact: true }).click()
		await page.setViewportSize({ width: 1580, height: 960 })
		await page.evaluate(() => window.scrollTo(0, 0))
		await expect
			.poll(() => page.locator('[data-state="active"] path.recharts-line-curve').count())
			.toBeGreaterThanOrEqual(4)
		await capture(page, `gpu-history${suffix}`)
		await page.setViewportSize({ width: 1580, height: 960 })
		await refreshDemo(request, demo.token, demo.systems)
		await page.goto("/")
		await page
			.getByRole("button", {
				name: locale === "en" ? /^Add\s*System$/ : /^添加\s*系统$/,
			})
			.click()
		await page.getByRole("tab", { name: "SSH", exact: true }).click()
		await expect(page.locator("#ssh-config-path")).toHaveValue("demo-ssh-config")
		await expect(page.getByRole("dialog").getByText("192.0.2.41", { exact: true })).toBeVisible()
		await page
			.getByRole("dialog")
			.getByRole("button", { name: locale === "en" ? "Select all" : "全选", exact: true })
			.click()
		await expect(page.getByRole("dialog").getByRole("checkbox", { checked: true })).toHaveCount(4)
		await capture(page, `ssh-hosts${suffix}`)
		await page.keyboard.press("Escape")
	}
	await page.evaluate(() => localStorage.setItem("lang", "zh-CN"))
	await page.setViewportSize({ width: 390, height: 980 })
	await page.evaluate(() => localStorage.setItem("besz-viewMode", JSON.stringify("grid")))
	await refreshDemo(request, demo.token, demo.systems)
	await page.goto("/")
	await expect(page.locator(`a[href="/system/${demoNames[0]}"]`).last()).toBeVisible()
	await capture(page, "overview-mobile")
	for (const theme of ["light", "dark"] as const) {
		await page.evaluate((value) => localStorage.setItem("ui-theme", value), theme)
		for (const width of [375, 768, 1280]) {
			await page.setViewportSize({ width, height: 900 })
			await page.goto("/")
			const homeLink = page.getByRole("link", { name: "Home", exact: true })
			await expect(homeLink).toHaveText("oh-my-beszel")
			await expect(page.locator('a[href*="/releases"]')).toHaveCount(0)
			const gradient = homeLink.locator("svg path").last()
			await homeLink.hover()
			await expect(gradient).toHaveCSS("opacity", "1")
			await homeLink.screenshot({ path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/wordmark-hover-${theme}-${width}.png` })
			await page.mouse.move(0, 0)
			await expect(gradient).toHaveCSS("opacity", "0")
			await homeLink.focus()
			await expect(gradient).toHaveCSS("opacity", "1")
			await homeLink.blur()
			await expect(gradient).toHaveCSS("opacity", "0")
			const navbar = homeLink.locator("..")
			const bounds = await navbar.evaluate((element) => ({
				width: element.scrollWidth,
				available: element.clientWidth,
			}))
			expect(bounds.width).toBeLessThanOrEqual(bounds.available)
			await page.screenshot({
				path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/branding-${theme}-${width}.png`,
				animations: "disabled",
				fullPage: true,
			})
		}
	}
	expect(pageErrors).toEqual([])
	expect(serverErrors).toEqual([])
	expect(consoleErrors).toEqual([])
	await writeFile(
		`${process.env.BESZEL_E2E_OUTPUT_DIR}/manifest.json`,
		JSON.stringify(
			{
				data: "Synthetic demonstration telemetry; no production data accessed",
				pageErrors,
				serverErrors,
				consoleErrors,
				captures,
			},
			null,
			2
		)
	)
})
