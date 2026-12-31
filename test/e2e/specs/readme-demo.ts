import { type APIRequestContext, expect } from "@playwright/test"

export function object(value: unknown): Record<string, unknown> {
	if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error("Expected API object")
	return Object.fromEntries(Object.entries(value))
}

export function string(value: unknown): string {
	if (typeof value !== "string") throw new Error("Expected API string")
	return value
}

export async function api(
	request: APIRequestContext,
	token: string,
	path: string,
	method = "GET",
	data?: object
): Promise<unknown> {
	const response = await request.fetch(path, { method, headers: { Authorization: token }, data })
	expect(response.ok(), `${method} ${path}: ${await response.text()}`).toBeTruthy()
	return response.status() === 204 ? null : response.json()
}

export const demoNames = [
	"demo-gpu-01",
	"demo-gpu-02",
	"demo-worker-01",
	"demo-storage-01",
	"demo-edge-01",
	"demo-build-01",
] as const

export async function seedDemo(request: APIRequestContext, user: string, password: string) {
	const auth = object(
		await api(request, "", "/api/collections/_superusers/auth-with-password", "POST", {
			identity: "screenshots@example.com",
			password,
		})
	)
	const token = string(auth.token)
	const systems: string[] = []
	for (const [index, name] of demoNames.entries()) {
		const created = object(
			await api(request, token, "/api/collections/systems/records", "POST", {
				name,
				host: `192.0.2.${11 + index}`,
				port: "1",
				users: [user],
			})
		)
		const id = string(created.id)
		await api(request, token, `/api/collections/systems/records/${id}`, "PATCH", { status: "paused" })
		systems.push(id)
	}
	const first = systems[0]
	if (!first) throw new Error("Missing demo system")
	const collection = object(await api(request, token, "/api/collections/system_stats"))
	if (!Array.isArray(collection.fields)) throw new Error("Missing historical stats schema")
	const fields = collection.fields.map((field: unknown) => object(field))
	// A distinct date field accepts historical timestamps in this disposable database.
	await api(request, token, "/api/collections/system_stats", "PATCH", {
		fields: fields.map((field) =>
			field.name === "created" ? { name: "created", id: "democreateddate", type: "date" } : field
		),
	})
	const now = Date.now()
	for (let minute = 59; minute >= 0; minute--) {
		const phase = (59 - minute) / 6
		const wave = Math.sin(phase)
		const cpu = Math.round(38 + wave * 14 + Math.cos(phase * 2) * 5)
		const stats = {
			cpu,
			cpub: [cpu - 8, 6, 2, 0, 100 - cpu],
			cpus: Array.from({ length: 16 }, (_, index) => Math.round(cpu + Math.sin(index + phase) * 10)),
			m: 128,
			mu: 61 + wave * 6,
			mp: 48 + wave * 5,
			mb: 24,
			s: 8,
			su: 0.2,
			d: 1800,
			du: 680 + phase * 2,
			dp: 38,
			dr: 25 + wave * 10,
			dw: 12 + wave * 5,
			ns: 8 + wave * 3,
			nr: 24 + Math.cos(phase) * 8,
			b: [8_000_000 + wave * 3_000_000, 24_000_000 + Math.cos(phase) * 8_000_000],
			la: [5.6 + wave, 5.2, 4.9],
			t: { cpu_package: 58 + wave * 6, nvme: 41 + wave * 2 },
			g: {
				"0": {
					n: "NVIDIA RTX 4090 · GPU 0",
					u: 65 + wave * 18,
					mu: 16_384 + wave * 1024,
					mt: 24_576,
					p: 275 + wave * 35,
				},
				"1": {
					n: "NVIDIA RTX 4090 · GPU 1",
					u: 48 + Math.cos(phase) * 20,
					mu: 12_288 + Math.cos(phase) * 2048,
					mt: 24_576,
					p: 220 + Math.cos(phase) * 30,
				},
			},
		}
		const record = object(
			await api(request, token, "/api/collections/system_stats/records", "POST", {
				system: first,
				type: "1m",
				created: new Date(now - minute * 60_000).toISOString(),
				stats,
			})
		)
		expect(new Date(string(record.created)).getTime()).toBe(now - minute * 60_000)
	}
	return { systems, token }
}

export async function refreshDemo(request: APIRequestContext, token: string, systems: readonly string[]) {
	for (const [index, id] of systems.entries()) {
		await api(request, token, `/api/collections/systems/records/${id}`, "PATCH", {
			status: "up",
			info: {
				h: demoNames[index],
				m: index < 2 ? "AMD Ryzen 9 7950X" : "Intel Xeon Silver 4314",
				c: 16,
				t: 32,
				k: "6.8.0",
				o: "Ubuntu 24.04 LTS",
				cpu: [42, 68, 26, 12, 18, 53][index],
				u: 1_320_000 + index * 51_000,
				mp: [48, 72, 34, 61, 21, 56][index],
				dp: [38, 46, 22, 64, 18, 41][index],
				b: 16.2 + index * 2,
				bb: (16 + index * 2) * 1_000_000,
				v: "0.18.8",
				ct: 1,
				...(index < 2
					? { g: index === 0 ? 78 : 63, gm: index === 0 ? 63 : 48, gi: "0", gf: index === 0 ? 8 : 12, gt: 24 }
					: {}),
				dt: 48 + index * 3,
			},
		})
	}
}
