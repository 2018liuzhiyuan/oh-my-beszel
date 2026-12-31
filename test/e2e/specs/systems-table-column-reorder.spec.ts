import { expect, type Page, test } from "@playwright/test"

const email = process.env.BESZEL_E2E_EMAIL ?? "column-e2e@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"

type RowSnapshot = Record<string, Record<string, string>>
type WidthSnapshot = Record<string, number>

async function authenticate(page: Page) {
	await page.goto("/")
	const tableHeader = page.locator("thead th[data-column-id]").first()
	const emailInput = page.locator('input[name="email"]')
	await expect(tableHeader.or(emailInput)).toBeVisible()
	if (await tableHeader.isVisible()) return

	await emailInput.fill(email)
	await page.locator('input[name="password"]').fill(password)
	const confirmation = page.locator('input[name="passwordConfirm"]')
	if (await confirmation.isVisible()) await confirmation.fill(password)
	await page.locator("form button").click()
	await expect(tableHeader).toBeVisible()
}

async function seedSystems(page: Page) {
	await page.evaluate(async () => {
		const auth = JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null") as {
			token?: string
			record?: { id?: string }
		} | null
		if (!auth?.token || !auth.record?.id) throw new Error("Missing authenticated PocketBase user")

		const headers = { Authorization: auth.token, "Content-Type": "application/json" }
		const listResponse = await fetch("/api/collections/systems/records?perPage=200", { headers })
		if (!listResponse.ok) throw new Error(`Unable to list systems: ${listResponse.status}`)
		const existing = (await listResponse.json()) as { items: Array<{ id: string; name: string }> }

		for (let index = 0; index < 4; index += 1) {
			const name = `column-e2e-${index + 1}`
			let record = existing.items.find((item) => item.name === name)
			if (!record) {
				const createResponse = await fetch("/api/collections/systems/records", {
					method: "POST",
					headers,
					body: JSON.stringify({
						name,
						host: "127.0.0.1",
						port: "1",
						users: [auth.record.id],
					}),
				})
				if (!createResponse.ok) throw new Error(`Unable to create ${name}: ${createResponse.status}`)
				record = (await createResponse.json()) as { id: string; name: string }
			}

			const updateResponse = await fetch(`/api/collections/systems/records/${record.id}`, {
				method: "PATCH",
				headers,
				body: JSON.stringify({
					status: "down",
					info: {
						cpu: 11 + index * 13,
						mp: 22 + index * 11,
						dp: 33 + index * 7,
						g: 44 + index * 5,
						gm: 55 + index * 3,
						mt: 66 + index * 2,
						gi: `${8 + index}`,
						gf: 77 - index * 4,
						bb: 1_048_576 * (index + 1),
						u: 12_345 + index * 1_000,
						v: "e2e",
						c: 8 + index,
						m: `e2e-${index + 1}`,
						h: name,
					},
				}),
			})
			if (!updateResponse.ok) throw new Error(`Unable to update ${name}: ${updateResponse.status}`)
		}
	})
}

async function seedTriggeredAlert(page: Page) {
	await page.evaluate(async () => {
		const auth = JSON.parse(localStorage.getItem("pocketbase_auth") ?? "null") as {
			token?: string
			record?: { id?: string }
		} | null
		if (!auth?.token || !auth.record?.id) throw new Error("Missing authenticated PocketBase user")

		const headers = { Authorization: auth.token, "Content-Type": "application/json" }
		const systemsResponse = await fetch("/api/collections/systems/records?perPage=200", { headers })
		if (!systemsResponse.ok) throw new Error(`Unable to list systems: ${systemsResponse.status}`)
		const systems = (await systemsResponse.json()) as { items: Array<{ readonly id: string; readonly name: string }> }
		const system = systems.items.find((item) => item.name === "column-e2e-1")
		if (!system) throw new Error("Missing seeded system column-e2e-1")

		const upsertResponse = await fetch("/api/beszel/user-alerts", {
			method: "POST",
			headers,
			body: JSON.stringify({
				name: "GpuMemoryFree",
				systems: [system.id],
				value: 50,
				min: 1,
				overwrite: true,
			}),
		})
		if (!upsertResponse.ok) throw new Error(`Unable to seed alert: ${upsertResponse.status}`)

		const query = new URLSearchParams({
			filter: `system = "${system.id}" && name = "GpuMemoryFree"`,
			perPage: "1",
		})
		const alertsResponse = await fetch(`/api/collections/alerts/records?${query}`, { headers })
		if (!alertsResponse.ok) throw new Error(`Unable to list alerts: ${alertsResponse.status}`)
		const alerts = (await alertsResponse.json()) as { items: Array<{ readonly id: string }> }
		const alert = alerts.items[0]
		if (!alert) throw new Error("Missing seeded GPU memory alert")

		const triggerResponse = await fetch(`/api/collections/alerts/records/${alert.id}`, {
			method: "PATCH",
			headers,
			body: JSON.stringify({ triggered: true }),
		})
		if (!triggerResponse.ok) throw new Error(`Unable to trigger alert: ${triggerResponse.status}`)
	})
}

function readHeaderIds(page: Page) {
	return page
		.locator("thead th[data-column-id]")
		.evaluateAll((headers) => headers.map((header) => header.getAttribute("data-column-id") ?? ""))
}

function readRows(page: Page): Promise<RowSnapshot> {
	return page
		.locator("tbody tr[data-system-id]")
		.evaluateAll((rows) =>
			Object.fromEntries(
				rows.map((row) => [
					row.getAttribute("data-system-id") ?? "",
					Object.fromEntries(
						Array.from(row.querySelectorAll<HTMLElement>("td[data-column-id]")).map((cell) => [
							cell.dataset.columnId ?? "",
							cell.innerText.trim(),
						])
					),
				])
			)
		)
}

function readHeaderWidths(page: Page): Promise<WidthSnapshot> {
	return page
		.locator("thead th[data-column-id]")
		.evaluateAll((headers) =>
			Object.fromEntries(
				headers.map((header) => [header.getAttribute("data-column-id") ?? "", header.getBoundingClientRect().width])
			)
		)
}

async function expectEveryRowToMatchHeaders(page: Page, expectedHeaderIds: readonly string[]) {
	await expect.poll(() => page.locator("tbody tr[data-system-id]").count()).toBeGreaterThanOrEqual(4)
	const cellIdSequences = await page
		.locator("tbody tr[data-system-id]")
		.evaluateAll((rows) =>
			rows.map((row) =>
				Array.from(row.querySelectorAll("td[data-column-id]"), (cell) => cell.getAttribute("data-column-id") ?? "")
			)
		)
	for (const cellIds of cellIdSequences) expect(cellIds).toEqual(expectedHeaderIds)
}

function moved(ids: readonly string[], activeId: string, targetId: string) {
	const next = [...ids]
	const activeIndex = next.indexOf(activeId)
	const targetIndex = next.indexOf(targetId)
	const [active] = next.splice(activeIndex, 1)
	next.splice(targetIndex, 0, active)
	return next
}

/** Columns that can be dragged: the fixed select/actions columns cannot. */
function movable(ids: readonly string[]): string[] {
	return ids.filter((id) => id !== "select" && id !== "actions")
}

/** Full expected header order with the fixed actions/checkbox columns restored. */
function withFixedColumns(movableIds: readonly string[]): string[] {
	return [...movableIds, "actions", "select"]
}

async function dragColumn(page: Page, activeId: string, targetId: string) {
	const source = page.locator(`th[data-column-id="${activeId}"] [data-column-drag-handle]`)
	const target = page.locator(`th[data-column-id="${targetId}"]`)
	await expect(source).toBeVisible()
	await expect(target).toBeVisible()
	const sourceBox = await source.boundingBox()
	const targetBox = await target.boundingBox()
	if (!sourceBox || !targetBox) throw new Error("Missing drag geometry")

	const sourceX = sourceBox.x + sourceBox.width / 2
	const sourceY = sourceBox.y + sourceBox.height / 2
	const targetX = targetBox.x + targetBox.width / 2
	const targetY = targetBox.y + targetBox.height / 2
	await page.mouse.move(sourceX, sourceY)
	await page.mouse.down()
	await page.mouse.move(sourceX + 4, sourceY)
	await expect(page.locator(`th[data-column-id="${activeId}"]`)).not.toHaveAttribute("data-dragging", "true")
	await page.mouse.move(sourceX + 10, sourceY)
	await page.mouse.move(targetX, targetY, { steps: 8 })
	await page.mouse.up()
}

test("column order refreshes every row and preserves automatic widths", async ({ page }, testInfo) => {
	const runtimeIssues: string[] = []
	await page.setViewportSize({ width: 1280, height: 900 })
	page.on("pageerror", (error) => runtimeIssues.push(`pageerror: ${error.message}`))
	page.on("console", (message) => {
		const text = message.text()
		const expectedAuthTransition = text.includes("status of 401 (Unauthorized)")
		const expectedFirstUserSettingsLookup = text.includes("get settings ClientResponseError 404:")
		const expectedRevokedFavicon = text.includes("net::ERR_FILE_NOT_FOUND")
		if (
			message.type() === "error" &&
			!expectedAuthTransition &&
			!expectedFirstUserSettingsLookup &&
			!expectedRevokedFavicon
		) {
			runtimeIssues.push(`console: ${text}`)
		}
	})
	page.on("requestfailed", (request) => {
		const failure = request.failure()?.errorText ?? "unknown failure"
		const expectedRevokedFavicon = request.url().startsWith("blob:") && failure.includes("ERR_FILE_NOT_FOUND")
		if (!expectedRevokedFavicon) runtimeIssues.push(`request: ${failure}: ${request.url()}`)
	})
	page.on("response", (response) => {
		if (response.status() >= 500) runtimeIssues.push(`http ${response.status()}: ${response.url()}`)
	})

	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.setItem("besz-systemsTableColumnSizingV1", JSON.stringify({ gpuFree: 480 }))
		if (!sessionStorage.getItem("column-reorder-e2e-initialized")) {
			localStorage.removeItem("besz-systemsTableColumnOrderV1")
			sessionStorage.setItem("column-reorder-e2e-initialized", "true")
		}
	})

	await authenticate(page)
	await seedSystems(page)
	await page.reload()
	await expect.poll(() => page.locator("tbody tr[data-system-id]").count()).toBeGreaterThanOrEqual(4)

	let headerIds = await readHeaderIds(page)
	expect(headerIds.length).toBeGreaterThanOrEqual(4)
	expect(headerIds.at(-1)).toBe("select")
	await expect(page.locator("[data-column-resize-handle]")).toHaveCount(0)
	const gpuFreeWidth = await page
		.locator('th[data-column-id="gpuFree"]')
		.evaluate((header) => header.getBoundingClientRect().width)
	expect(gpuFreeWidth).toBeLessThan(240)
	const widthsBeforeMoves = await readHeaderWidths(page)
	const rowsBeforeMoves = await readRows(page)

	let movableIds = movable(headerIds)
	for (const [activeIndex, targetIndex] of [
		[0, 2],
		[3, 1],
		[1, 4],
	] as const) {
		const activeId = movableIds[activeIndex]
		const targetId = movableIds[targetIndex]
		const expectedMovable = moved(movableIds, activeId, targetId)
		await dragColumn(page, activeId, targetId)
		await expect.poll(() => readHeaderIds(page)).toEqual(withFixedColumns(expectedMovable))
		await expectEveryRowToMatchHeaders(page, withFixedColumns(expectedMovable))
		expect(await readRows(page)).toEqual(rowsBeforeMoves)
		movableIds = expectedMovable
	}
	headerIds = withFixedColumns(movableIds)
	expect(headerIds.at(-1)).toBe("select")

	const widthsAfterMoves = await readHeaderWidths(page)
	for (const columnId of Object.keys(widthsBeforeMoves)) {
		expect(widthsAfterMoves[columnId]).toBeCloseTo(widthsBeforeMoves[columnId], 0)
	}

	await page.reload()
	await expect.poll(() => readHeaderIds(page)).toEqual(headerIds)
	await expectEveryRowToMatchHeaders(page, headerIds)
	expect(await readRows(page)).toEqual(rowsBeforeMoves)
	const widthsAfterReload = await readHeaderWidths(page)
	for (const columnId of Object.keys(widthsBeforeMoves)) {
		expect(widthsAfterReload[columnId]).toBeCloseTo(widthsBeforeMoves[columnId], 0)
	}

	expect(runtimeIssues).toEqual([])
	await page.screenshot({ path: testInfo.outputPath("columns-final.png"), fullPage: true, animations: "disabled" })
})

test("shows a clear insertion target and moves the full column as one unit", async ({ page }, testInfo) => {
	// Given
	await page.setViewportSize({ width: 1280, height: 900 })
	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.removeItem("besz-systemsTableColumnOrderV1")
	})
	await authenticate(page)
	await seedSystems(page)
	await page.reload()
	const headerIds = await readHeaderIds(page)
	const movableIds = movable(headerIds)
	const activeId = movableIds[0]
	const targetId = movableIds[2]
	const source = page.locator(`th[data-column-id="${activeId}"] [data-column-drag-handle]`)
	const target = page.locator(`th[data-column-id="${targetId}"]`)
	const sourceBox = await source.boundingBox()
	const targetBox = await target.boundingBox()
	if (!sourceBox || !targetBox) throw new Error("Missing drag geometry")

	// When
	await page.mouse.move(sourceBox.x + sourceBox.width / 2, sourceBox.y + sourceBox.height / 2)
	await page.mouse.down()
	await page.mouse.move(sourceBox.x + sourceBox.width / 2 + 4, sourceBox.y + sourceBox.height / 2)
	await expect(page.locator(`th[data-column-id="${activeId}"]`)).not.toHaveAttribute("data-dragging", "true")
	await page.mouse.move(sourceBox.x + sourceBox.width / 2 + 10, sourceBox.y + sourceBox.height / 2)
	await page.mouse.move(targetBox.x + targetBox.width / 2, targetBox.y + targetBox.height / 2, { steps: 8 })

	// Then
	await expect(page.locator(`th[data-column-id="${activeId}"]`)).toHaveAttribute("data-dragging", "true")
	await expect(target).toHaveAttribute("data-drop-position", /before|after/)
	const activeHeaderTransform = await page
		.locator(`th[data-column-id="${activeId}"]`)
		.evaluate((element) => getComputedStyle(element).transform)
	expect(activeHeaderTransform).not.toBe("none")
	const activeCellTransforms = await page
		.locator(`tbody td[data-column-id="${activeId}"]`)
		.evaluateAll((cells) => cells.map((cell) => getComputedStyle(cell).transform))
	expect(activeCellTransforms.length).toBeGreaterThan(0)
	expect(activeCellTransforms.every((transform) => transform !== "none")).toBe(true)
	await page.screenshot({ path: testInfo.outputPath("column-drag-active.png"), fullPage: true })
	await page.mouse.up()
	const expectedIds = withFixedColumns(moved(movableIds, activeId, targetId))
	await expect.poll(() => readHeaderIds(page)).toEqual(expectedIds)
	await expectEveryRowToMatchHeaders(page, expectedIds)
})

test("supports keyboard column reordering", async ({ page }) => {
	// Given
	await page.setViewportSize({ width: 1280, height: 900 })
	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.removeItem("besz-systemsTableColumnOrderV1")
	})
	await authenticate(page)
	await seedSystems(page)
	await page.reload()
	const headerIds = await readHeaderIds(page)
	const movableIds = movable(headerIds)
	const activeId = movableIds[0]
	const handle = page.locator(`th[data-column-id="${activeId}"] [data-column-drag-handle]`)

	// When
	await handle.focus()
	await handle.press("Space")
	await expect(page.locator(`th[data-column-id="${activeId}"]`)).toHaveAttribute("data-dragging", "true")
	await handle.press("ArrowRight")
	await expect(page.locator(`th[data-column-id="${movableIds[1]}"]`)).toHaveAttribute("data-drop-position", "after")
	await handle.press("Space")

	// Then
	const expectedIds = withFixedColumns(moved(movableIds, activeId, movableIds[1]))
	await expect.poll(() => readHeaderIds(page)).toEqual(expectedIds)
	await expectEveryRowToMatchHeaders(page, expectedIds)
})

test("cancels an active column drag with Escape", async ({ page }) => {
	// Given
	await page.setViewportSize({ width: 1280, height: 900 })
	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.removeItem("besz-systemsTableColumnOrderV1")
	})
	await authenticate(page)
	await seedSystems(page)
	await page.reload()
	const headerIds = await readHeaderIds(page)
	const activeId = movable(headerIds)[0]
	const handle = page.locator(`th[data-column-id="${activeId}"] [data-column-drag-handle]`)

	// When
	await handle.focus()
	await handle.press("Space")
	await expect(page.locator(`th[data-column-id="${activeId}"]`)).toHaveAttribute("data-dragging", "true")
	await handle.press("ArrowRight")
	await expect(page.locator(`th[data-column-id="${movable(headerIds)[1]}"]`)).toHaveAttribute(
		"data-drop-position",
		"after"
	)
	await handle.press("Escape")

	// Then
	await expect.poll(() => readHeaderIds(page)).toEqual(headerIds)
	await expectEveryRowToMatchHeaders(page, headerIds)
})

test("fills the table proportionally and keeps the checkbox column at the far edge", async ({ page }, testInfo) => {
	// Given
	await page.setViewportSize({ width: 1280, height: 900 })
	await page.addInitScript(() => {
		localStorage.setItem("lang", "zh-CN")
		localStorage.setItem("besz-viewMode", JSON.stringify("table"))
		localStorage.removeItem("besz-systemsTableColumnSizingV1")
	})
	await authenticate(page)
	await seedSystems(page)
	await seedTriggeredAlert(page)

	// When
	await page.reload()
	const actionsHeader = page.locator('thead th[data-column-id="actions"]')
	const actionsCell = page.locator('tbody td[data-column-id="actions"]').first()
	const systemCell = page.locator('tbody td[data-column-id="system"]').first()
	const systemNameLink = systemCell.locator("a").first()
	const activeAlert = page.locator('[role="alert"]').filter({ hasText: "column-e2e-1" }).first()
	const dismissButton = activeAlert.locator("button[aria-label]")
	await expect(actionsHeader).toBeVisible()
	await expect(actionsHeader).toContainText("操作")
	await expect(actionsHeader.locator("[data-column-drag-handle]")).toHaveCount(0)
	const actionButtons = actionsCell.locator("button")
	await expect(actionButtons).toHaveCount(2)
	// the system cell hosts the row drag handle; no other buttons belong there
	await expect(systemCell.locator("button:not([data-row-drag-handle])")).toHaveCount(0)
	await expect(systemNameLink.evaluate((element) => element.clientWidth)).resolves.toBeGreaterThanOrEqual(32)
	await actionButtons.last().click()
	await expect(page.getByRole("menu")).toBeVisible()
	await page.keyboard.press("Escape")
	await expect(dismissButton).toBeVisible()

	// Then
	for (const width of [1920, 1280, 768, 375] as const) {
		await page.setViewportSize({ width, height: 900 })
		// the table re-lays out asynchronously after a resize; wait for it
		if (width >= 1280) {
			await expect
				.poll(() =>
					page.evaluate(() => {
						const table = document.querySelector<HTMLElement>("table")
						const owner = table?.parentElement?.parentElement
						if (!table || !owner) return Number.NaN
						return Math.abs(table.getBoundingClientRect().width - owner.clientWidth)
					})
				)
				.toBeLessThanOrEqual(2)
		} else {
			await expect
				.poll(() =>
					page.evaluate(() => {
						const owner = document.querySelector("table")?.parentElement?.parentElement
						return owner ? owner.scrollWidth - owner.clientWidth : -1
					})
				)
				.toBeGreaterThan(0)
		}
		const layout = await page.evaluate(() => {
			const table = document.querySelector<HTMLElement>("table")
			const scrollOwner = table?.parentElement?.parentElement
			if (!table || !scrollOwner) throw new Error("Missing table scroll owner")
			const rect = (selector: string) => {
				const element = document.querySelector<HTMLElement>(selector)
				if (!element) throw new Error(`Missing layout element: ${selector}`)
				const bounds = element.getBoundingClientRect()
				return {
					width: bounds.width,
					centerX: bounds.x + bounds.width / 2,
					centerY: bounds.y + bounds.height / 2,
				}
			}
			return {
				table: table.getBoundingClientRect(),
				scrollOwner: scrollOwner.getBoundingClientRect(),
				clientWidth: scrollOwner.clientWidth,
				scrollWidth: scrollOwner.scrollWidth,
				actions: rect('thead th[data-column-id="actions"]'),
				select: rect('thead th[data-column-id="select"]'),
				system: rect('thead th[data-column-id="system"]'),
				actionButtonWidths: Array.from(
					document.querySelectorAll<HTMLElement>('tbody td[data-column-id="actions"] button')
				).map((button) => button.getBoundingClientRect().width),
				button: rect('[role="alert"] button[aria-label]'),
				glyph: rect('[role="alert"] button[aria-label] span'),
			}
		})
		const buttonPaddingInlineStart = await dismissButton.evaluate(
			(button) => getComputedStyle(button).paddingInlineStart
		)

		expect(layout.actions.width).toBe(80)
		for (const buttonWidth of layout.actionButtonWidths) expect(buttonWidth).toBeGreaterThanOrEqual(35.5)
		expect(Math.abs(layout.select.centerX + layout.select.width / 2 - layout.table.right)).toBeLessThanOrEqual(1)
		expect(
			Math.abs(layout.actions.centerX + layout.actions.width / 2 - (layout.table.right - layout.select.width))
		).toBeLessThanOrEqual(1)
		if (width >= 1280) {
			expect(layout.system.width).toBeGreaterThan(100)
			expect(layout.system.width / layout.table.width).toBeLessThan(0.2)
		} else {
			expect(layout.scrollWidth).toBeGreaterThan(layout.clientWidth)
		}
		expect(Math.abs(layout.button.centerX - layout.glyph.centerX)).toBeLessThanOrEqual(0.5)
		expect(Math.abs(layout.button.centerY - layout.glyph.centerY)).toBeLessThanOrEqual(0.5)
		expect(buttonPaddingInlineStart).toBe("0px")
		await actionsHeader.scrollIntoViewIfNeeded()
		await page.screenshot({
			path: testInfo.outputPath(`actions-alert-layout-${width}.png`),
			fullPage: true,
			animations: "disabled",
		})
	}
})
