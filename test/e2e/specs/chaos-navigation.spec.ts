import { expect, type Page, test } from "@playwright/test"

const email = process.env.BESZEL_E2E_EMAIL ?? "chaos-e2e@example.com"
const password = process.env.BESZEL_E2E_PASSWORD ?? "Beszel-E2E-2026!"

/** deterministic shuffle for reproducible chaos */
function shuffle<T>(items: T[], random: () => number): T[] {
	const next = [...items]
	for (let i = next.length - 1; i > 0; i -= 1) {
		const j = Math.floor(random() * (i + 1))
		;[next[i], next[j]] = [next[j]!, next[i]!]
	}
	return next
}

async function login(page: Page) {
	await page.goto("/")
	const tableHeader = page.locator("thead th[data-column-id]").first()
	const emailInput = page.locator('input[name="email"]')
	await expect(tableHeader.or(emailInput)).toBeVisible()
	if (await emailInput.isVisible()) {
		await emailInput.fill(email)
		await page.locator('input[name="password"]').fill(password)
		const confirmation = page.locator('input[name="passwordConfirm"]')
		if (await confirmation.isVisible()) await confirmation.fill(password)
		await page.locator("form button").click()
	}
	await expect(tableHeader).toBeVisible({ timeout: 20_000 })
}

type SshRead = { readonly status: number; readonly path: string; readonly hosts: number }

/** watch every /api/beszel/ssh-hosts call; each must auto-read the default config */
function trackSshReads(page: Page, reads: SshRead[]) {
	page.on("response", async (response) => {
		if (!response.url().includes("/api/beszel/ssh-hosts")) return
		let status = response.status()
		let path = ""
		let hosts = -1
		try {
			const body = (await response.json()) as { path?: string; hosts?: unknown[] }
			path = body.path ?? ""
			hosts = Array.isArray(body.hosts) ? body.hosts.length : -1
		} catch {
			// non-JSON failure body; leave defaults
		}
		reads.push({ status, path, hosts })
	})
}

async function openAddSystemAndVerifySsh(page: Page, reads: SshRead[], attempt: number) {
	const before = reads.length
	await page.getByRole("button", { name: "Add System" }).click()
	await page.getByRole("tab", { name: "SSH" }).click()
	// the SSH tab auto-loads the config from the OS default location
	await expect
		.poll(() => reads.length, { timeout: 15_000 })
		.toBeGreaterThan(before)
	const read = reads.at(-1)
	expect(read, `ssh-hosts read #${attempt}`).toBeDefined()
	expect(read?.status, `ssh-hosts status #${attempt}`).toBe(200)
	expect(read?.hosts, `ssh-hosts host count #${attempt}`).toBeGreaterThan(0)
	expect(read?.path, `ssh-hosts path #${attempt} (OS default)`).toMatch(/\.ssh[\\/](ssh_)?config/)
	await expect(page.locator("#ssh-config-path")).not.toHaveValue("")
	await page.keyboard.press("Escape")
	await expect(page.getByRole("tab", { name: "SSH" })).toBeHidden()
}

const PAGE_PATHS = ["/", "/containers", "/smart", "/settings/general", "/settings/tokens", "/settings/hub-logs"] as const

test("chaos navigation keeps working and add-system always auto-reads the SSH config", async ({ page }) => {
	test.setTimeout(420_000)
	const rounds = Number(process.env.BESZEL_CHAOS_ROUNDS ?? 6)
	const pageErrors: string[] = []
	const runtimeIssues: string[] = []
	const reads: SshRead[] = []
	page.on("pageerror", (error) => pageErrors.push(`pageerror: ${error.message}`))
	page.on("console", (message) => {
		const text = message.text()
		const benign =
			text.includes("status of 401 (Unauthorized)") ||
			text.includes("get settings ClientResponseError 404:") ||
			text.includes("net::ERR_FILE_NOT_FOUND")
		if (message.type() === "error" && !benign) runtimeIssues.push(`console: ${text}`)
	})
	page.on("requestfailed", (request) => {
		const failure = request.failure()?.errorText ?? "unknown"
		const benignFavicon = request.url().startsWith("blob:") && failure.includes("ERR_FILE_NOT_FOUND")
		if (!benignFavicon) runtimeIssues.push(`request: ${failure}: ${request.url()}`)
	})
	trackSshReads(page, reads)

	await login(page)
	let seed = 0x5eed_2026
	const random = () => {
		seed = (seed * 1_103_515_245 + 12_345) % 2_147_483_648
		return seed / 2_147_483_648
	}

	for (let round = 1; round <= rounds; round += 1) {
		// rapid randomized page sweeps
		for (const path of shuffle([...PAGE_PATHS], random)) {
			await page.goto(path)
			await expect(page.getByRole("link", { name: "Home" })).toBeVisible()
		}

		// repeated add-system dialog cycles: SSH config must load every time
		for (let attempt = 1; attempt <= 3; attempt += 1) {
			await openAddSystemAndVerifySsh(page, reads, round * 10 + attempt)
		}

		// chaos toggles run on the home page where the controls live
		await page.goto("/")
		await expect(page.locator("thead th[data-column-id]").first()).toBeVisible()
		const action = Math.floor(random() * 2)
		if (action === 0) {
			await page.getByRole("button", { name: /切换主题|Switch theme/ }).click()
		} else {
			// search box interaction (stable across languages)
			await page.getByRole("button", { name: /Search|搜索/ }).click()
			await page.keyboard.type("gpu", { delay: 10 })
			await page.keyboard.press("Escape")
		}

		// settle back home between rounds
		await page.goto("/")
		await expect(page.locator("thead th[data-column-id]").first()).toBeVisible()
	}

	expect(reads.length, "ssh-hosts auto-read attempts").toBeGreaterThanOrEqual(rounds * 3)
	for (const read of reads) {
		expect(read.status).toBe(200)
		expect(read.path).toMatch(/\.ssh[\\/](ssh_)?config/)
	}
	expect(pageErrors, "no page errors during chaos").toEqual([])
	expect(runtimeIssues, "no runtime issues during chaos").toEqual([])
})
