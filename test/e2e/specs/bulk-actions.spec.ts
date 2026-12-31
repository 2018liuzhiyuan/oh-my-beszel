import { expect, type APIRequestContext, type Page, test } from "@playwright/test"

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
	if (method === "GET" && response.status() === 404) return null
	expect(response.ok(), `${method} ${path}: ${await response.text()}`).toBeTruthy()
	return response.status() === 204 ? null : response.json()
}
async function login(page: Page) {
	const baseURL = process.env.BESZEL_E2E_BASE_URL
	if (!baseURL || !/^http:\/\/127\.0\.0\.1:\d+$/.test(baseURL) || baseURL.endsWith(":8090")) throw new Error("An isolated loopback Hub is required")
	await page.goto("/")
	const emailInput = page.locator('input[name="email"]')
	try {
		await emailInput.waitFor({ state: "visible", timeout: 8_000 })
		await emailInput.fill(process.env.BESZEL_E2E_EMAIL ?? "bulk-actions-e2e@example.com")
		await page.locator('input[name="password"]').fill(process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!")
		await page.locator("form button").click()
		await expect(emailInput).not.toBeVisible()
	} catch {
		// no form: the hub authenticates silently
	}
	const deadline = Date.now() + 15_000
	let auth: unknown = null
	while (Date.now() < deadline) {
		auth = await page.evaluate(() => {
			try {
				return JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null")
			} catch {
				return null
			}
		})
		if (auth && typeof auth === "object" && "token" in (auth as Record<string, unknown>)) break
		auth = null
		await page.waitForTimeout(500)
	}
	if (!auth) throw new Error("Authentication did not complete")
	const record = object(auth)
	return { token: string(record.token), user: string(object(record.record).id) }
}
async function capture(page: Page, label: string) {
	await page.evaluate(() => document.fonts.ready)
	await page.screenshot({ path: `${process.env.BESZEL_E2E_OUTPUT_DIR}/${label}.png`, animations: "disabled" })
}

async function createSystem(request: APIRequestContext, token: string, user: string, name: string): Promise<string> {
	const created = object(
		await api(request, token, "/api/collections/systems/records", "POST", {
			name,
			host: "127.0.0.1",
			port: "1",
			users: [user],
			status: "pending",
		})
	)
	return string(created.id)
}

async function firstRowSystemId(page: Page): Promise<string> {
	return page.evaluate(() => {
		const row = document.querySelector("tbody tr[data-system-id]")
		return row instanceof HTMLElement ? (row.dataset.systemId ?? "") : ""
	})
}

// Mirrors the column-reorder spec's dnd-kit mouse technique: small moves to
// pass the MouseSensor activation distance, then a stepped move onto the target.
async function dragRowOntoRow(page: Page, activeId: string, overId: string) {
	const source = page.locator(`tr[data-system-id="${activeId}"] [data-row-drag-handle]`)
	const target = page.locator(`tr[data-system-id="${overId}"]`)
	const sourceBox = await source.boundingBox()
	const targetBox = await target.boundingBox()
	if (!sourceBox || !targetBox) throw new Error("Missing row drag geometry")
	const sourceX = sourceBox.x + sourceBox.width / 2
	const sourceY = sourceBox.y + sourceBox.height / 2
	await page.mouse.move(sourceX, sourceY)
	await page.mouse.down()
	await page.mouse.move(sourceX, sourceY + 4)
	await expect(page.locator(`tr[data-system-id="${activeId}"]`)).not.toHaveAttribute("data-row-dragging", "true")
	await page.mouse.move(sourceX, sourceY + 10)
	await page.mouse.move(targetBox.x + targetBox.width / 2, targetBox.y + targetBox.height / 2, { steps: 8 })
	await expect(page.locator(`tr[data-system-id="${activeId}"]`)).toHaveAttribute("data-row-dragging", "true")
	await page.mouse.up()
}

test("bulk select deletes systems and rows can be dragged to reorder", async ({ page, request }) => {
	test.setTimeout(240_000)
	const pageErrors: string[] = []
	page.on("pageerror", (error) => pageErrors.push(error.message))
	await page.setViewportSize({ width: 1280, height: 900 })
	const { token, user } = await login(page)

	// Given: three systems to delete.
	const doomed = await Promise.all(
		["bulk-qa-a", "bulk-qa-b", "bulk-qa-c"].map((name) => createSystem(request, token, user, name))
	)

	// When: select all rows through the header checkbox.
	await page.goto("/")
	for (const id of doomed) {
		await expect(page.locator(`tr[data-system-id="${id}"]`)).toBeVisible()
	}
	await page.locator('th[data-column-id="select"] button[role="checkbox"]').click()
	await expect(page.getByText("3 selected")).toBeVisible()
	for (const id of doomed) {
		await expect(page.locator(`tr[data-system-id="${id}"] button[role="checkbox"]`)).toHaveAttribute("aria-checked", "true")
	}
	await capture(page, "bulk-selected")

	// And: confirm deletion in the dialog.
	await page.getByRole("button", { name: "Delete selected" }).click()
	await expect(page.getByText("Delete 3 systems?")).toBeVisible()
	await page.getByRole("button", { name: "Delete 3 systems" }).click()

	// Then: rows, records, and cascaded fingerprints are gone.
	await expect(page.getByText("3 selected")).toBeHidden()
	for (const id of doomed) {
		await expect(page.locator(`tr[data-system-id="${id}"]`)).toHaveCount(0, { timeout: 30_000 })
		expect(await api(request, token, `/api/collections/systems/records/${id}`)).toBeNull()
		const filter = encodeURIComponent(`system = "${id}"`)
		const fingerprints = object(await api(request, token, `/api/collections/fingerprints/records?filter=${filter}`))
		expect(fingerprints.items).toEqual([])
	}
	await capture(page, "bulk-deleted")

	// Given: two systems; alphabetical sorting puts reorder-qa-a first.
	const idAlpha = await createSystem(request, token, user, "reorder-qa-a")
	const idBeta = await createSystem(request, token, user, "reorder-qa-b")
	await page.goto("/")
	await expect(page.locator(`tr[data-system-id="${idAlpha}"]`)).toBeVisible()
	await expect(page.locator(`tr[data-system-id="${idBeta}"]`)).toBeVisible()
	expect(await firstRowSystemId(page)).toBe(idAlpha)

	// When: the first row is dragged onto the second.
	await dragRowOntoRow(page, idAlpha, idBeta)

	// Then: the dragged row lands below its target and the order persists.
	await expect.poll(() => firstRowSystemId(page), { timeout: 10_000 }).toBe(idBeta)
	await capture(page, "row-reordered")
	await page.reload()
	await expect(page.locator(`tr[data-system-id="${idAlpha}"]`)).toBeVisible()
	await expect.poll(() => firstRowSystemId(page)).toBe(idBeta)
	const storedOrder = await page.evaluate(() => JSON.parse(localStorage.getItem("besz-systemsTableRowOrderV1") ?? "[]") as string[])
	expect(storedOrder.indexOf(idBeta)).toBeGreaterThanOrEqual(0)
	expect(storedOrder.indexOf(idBeta)).toBeLessThan(storedOrder.indexOf(idAlpha))

	expect(pageErrors, "no unexpected page errors").toEqual([])
})
