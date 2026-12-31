import { defineConfig, devices } from "@playwright/test"

const outputDirectory = process.env.BESZEL_E2E_OUTPUT_DIR ?? "test-results"

export default defineConfig({
	testDir: "./specs",
	fullyParallel: false,
	workers: 1,
	retries: 0,
	timeout: 240_000,
	expect: {
		timeout: 15_000,
	},
	outputDir: `${outputDirectory}/playwright`,
	reporter: [
		["line"],
		["json", { outputFile: `${outputDirectory}/results.json` }],
	],
	use: {
		baseURL: process.env.BESZEL_E2E_BASE_URL ?? "http://127.0.0.1:8090",
		locale: "zh-CN",
		timezoneId: "Asia/Shanghai",
		trace: "retain-on-failure",
		screenshot: "only-on-failure",
		video: "retain-on-failure",
	},
	projects: [
		{
			name: "linux-chromium",
			use: {
				...devices["Desktop Chrome"],
				browserName: "chromium",
				channel: "chromium",
			},
		},
	],
})
