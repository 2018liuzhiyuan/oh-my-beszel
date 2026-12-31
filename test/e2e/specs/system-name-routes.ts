import { expect, type APIRequestContext, type Page } from "@playwright/test"
import { api, demoNames } from "./readme-demo"

export async function checkSystemNameRoutes(
	page: Page,
	request: APIRequestContext,
	token: string,
	ids: readonly string[]
) {
	const [first, second] = ids
	if (!first || !second) throw new Error("Two demonstration systems are required")
	await page.goto("/")
	await page.getByRole("link", { name: demoNames[0], exact: true }).filter({ hasText: demoNames[0] }).first().click()
	await expect(page).toHaveURL(new RegExp(`/system/${demoNames[0]}$`))
	await page.reload()
	await expect(page.getByRole("heading", { name: demoNames[0], exact: true })).toBeVisible()
	await page.goto("/")
	await page.goto(`/system/${first}?source=bookmark#charts`)
	await expect(page).toHaveURL(new RegExp(`/system/${demoNames[0]}\\?source=bookmark#charts$`))
	await expect(page.getByRole("heading", { name: demoNames[0], exact: true })).toBeVisible()
	await page.goBack()
	await expect(page).toHaveURL(`${new URL(page.url()).origin}/`)
	await page.goForward()
	await expect(page).toHaveURL(new RegExp(`/system/${demoNames[0]}\\?source=bookmark#charts$`))
	await expect(page.getByRole("heading", { name: demoNames[0], exact: true })).toBeVisible()
	await page.keyboard.press("Shift+ArrowRight")
	await expect(page).not.toHaveURL(new RegExp(`/system/${demoNames[0]}`))
	await page.goto(`/system/${first}`)
	await page.waitForLoadState("networkidle")
	await api(request, token, `/api/collections/systems/records/${first}`, "PATCH", { name: "GPU Server / A" })
	await expect(page).toHaveURL(/\/system\/GPU-Server-A$/)
	await expect(page.getByRole("heading", { name: "GPU Server / A", exact: true })).toBeVisible()
	await page.reload()
	await expect(page.getByRole("heading", { name: "GPU Server / A", exact: true })).toBeVisible()
	await page.waitForLoadState("networkidle")
	await api(request, token, `/api/collections/systems/records/${second}`, "PATCH", { name: "GPU-Server-A" })
	await expect(page).toHaveURL(new RegExp(`/system/GPU-Server-A~${first}$`))
	await page.goto(`/system/${second}`)
	await expect(page).toHaveURL(new RegExp(`/system/GPU-Server-A~${second}$`))
	await expect(page.getByRole("heading", { name: "GPU-Server-A", exact: true })).toBeVisible()
	await page.waitForLoadState("networkidle")
	await api(request, token, `/api/collections/systems/records/${first}`, "PATCH", { name: "GPU-Server-A" })
	await expect(page).toHaveURL(new RegExp(`/system/GPU-Server-A~${second}$`))
	await api(request, token, `/api/collections/systems/records/${first}`, "PATCH", { name: "Renamed-first" })
	await expect(page).toHaveURL(/\/system\/GPU-Server-A$/)
	await page.goto(`/system/GPU-Server-A~${second}`)
	await expect(page).toHaveURL(/\/system\/GPU-Server-A$/)
	await expect(page.getByRole("heading", { name: "GPU-Server-A", exact: true })).toBeVisible()
	await page.waitForLoadState("networkidle")
	await api(request, token, `/api/collections/systems/records/${second}`, "PATCH", { name: "训练服务器" })
	await expect.poll(() => decodeURIComponent(new URL(page.url()).pathname)).toBe("/system/训练服务器")
	await page.reload()
	await expect(page.getByRole("heading", { name: "训练服务器", exact: true })).toBeVisible()

	const cases: readonly (readonly [string, string])[] = [
		["16.7", "16.7"],
		[first, `${first}~${second}`],
		["Pro6000_2", "Pro6000_2"],
		["[2001:db8::1]", "2001-db8-1"],
		["100% GPU?#", "100-GPU"],
		["gpu%2Fadmin", "gpu-2Fadmin"],
		["../../admin", "..-..-admin"],
		["//evil.example/a", "evil.example-a"],
		["https://example.com/a", "https-example.com-a"],
		["gpu\\node", "gpu-node"],
		["ＧＰＵ＿０１", "GPU_01"],
		["Cafe\u0301", "Café"],
		["𠮷野服务器", "𠮷野服务器"],
		["__proto__", "__proto__"],
		["constructor", "constructor"],
		["toString", "toString"],
		["🚀", `system~${second}`],
		["???", `system~${second}`],
		[".", `system~${second}`],
		["..", `system~${second}`],
		["x".repeat(4000), `${"x".repeat(80)}~${second}`],
		["训练服务器".repeat(200), `${"训练服务器".repeat(16)}~${second}`],
	]
	const origin = new URL(page.url()).origin
	for (const [name, slug] of cases) {
		await page.waitForLoadState("networkidle")
		await api(request, token, `/api/collections/systems/records/${second}`, "PATCH", { name })
		await expect.poll(() => decodeURIComponent(new URL(page.url()).pathname)).toBe(`/system/${slug}`)
		const response = await page.reload()
		expect(response?.status()).toBe(200)
		expect(new URL(page.url()).origin).toBe(origin)
		expect(new URL(page.url()).search + new URL(page.url()).hash).toBe("")
		await expect(page.getByRole("heading", { name, exact: true })).toBeVisible()
	}
	await page.goto("/")
	await page
		.getByRole("link", { name: cases.at(-1)?.[0], exact: true })
		.filter({ hasText: cases.at(-1)?.[0] ?? "" })
		.first()
		.click()
	await expect.poll(() => decodeURIComponent(new URL(page.url()).pathname)).toBe(`/system/${cases.at(-1)?.[1]}`)
	await page.goBack()
	await expect(page).toHaveURL(`${origin}/`)
}
