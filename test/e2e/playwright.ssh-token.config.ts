import { defineConfig } from "@playwright/test"
import base from "./playwright.config"

export default defineConfig({
	...base,
	use: { ...base.use, video: "off", actionTimeout: 15_000, locale: "en-US" },
})
