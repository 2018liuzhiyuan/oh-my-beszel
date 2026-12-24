import { getSystemPath } from "@/lib/system-links"
import { alertInfo } from "@/lib/alerts"
import {
	alertSnoozeKey,
	alertSnoozeMinutesStorageKey,
	alertSnoozesStorageKey,
	getAlertSnoozedUntil,
	isAlertSnoozed,
	pruneAlertSnoozes,
	readAlertSnoozeMinutes,
	readAlertSnoozes,
	writeAlertSnoozes,
} from "@/lib/alert-snooze"
import { pb } from "@/lib/api"
import { $alerts, $alertsLoaded, $allSystemsById } from "@/lib/stores"
import type { AlertRecord } from "@/types"
import { t } from "@lingui/core/macro"
import { Plural, Trans } from "@lingui/react/macro"
import { useStore } from "@nanostores/react"
import { useEffect, useMemo, useState } from "react"
import { cn } from "@/lib/utils"
import { AlertDismissButton } from "./alert-dismiss-button"
import { Link } from "./router"
import { Alert, AlertTitle, AlertDescription } from "./ui/alert"
import { Button } from "./ui/button"
import { Card, CardHeader, CardTitle, CardContent } from "./ui/card"

export const ActiveAlerts = () => {
	const alerts = useStore($alerts)
	const alertsLoaded = useStore($alertsLoaded)
	const systems = useStore($allSystemsById)
	const [now, setNow] = useState(Date.now)
	const userId = pb.authStore.record?.id
	const snoozesStorageKey = alertSnoozesStorageKey(userId)
	const minutesStorageKey = alertSnoozeMinutesStorageKey(userId)
	const [snoozes, setSnoozes] = useState(() => readAlertSnoozes(localStorage, snoozesStorageKey))

	const alertKeys = useMemo(() => {
		const keys = new Set<string>()
		for (const systemAlerts of Object.values(alerts)) {
			for (const alert of systemAlerts.values()) keys.add(alertSnoozeKey(alert))
		}
		return keys
	}, [alerts])

	const { activeAlerts, snoozedCount } = useMemo(() => {
		const active: AlertRecord[] = []
		let snoozed = 0

		for (const systemId of Object.keys(alerts)) {
			for (const alert of alerts[systemId].values()) {
				const systemStatus = systems[alert.system]?.status
				if (systemStatus === "paused") {
					continue
				}
				if (alert.name === "Status" && (systemStatus === "up" || systemStatus === "pending")) {
					continue
				}
				if (!alert.triggered || !(alert.name in alertInfo)) {
					continue
				}
				if (isAlertSnoozed(snoozes[alertSnoozeKey(alert)], now)) {
					snoozed++
				} else {
					active.push(alert)
				}
			}
		}

		// Show offline Status alerts first, then sort by system name.
		active.sort((a, b) => {
			if (a.name === "Status" && b.name !== "Status") return -1
			if (a.name !== "Status" && b.name === "Status") return 1
			const nameA = systems[a.system]?.name ?? a.system
			const nameB = systems[b.system]?.name ?? b.system
			return nameA.localeCompare(nameB)
		})

		return { activeAlerts: active, snoozedCount: snoozed }
	}, [alerts, now, snoozes, systems])

	useEffect(() => {
		setSnoozes(readAlertSnoozes(localStorage, snoozesStorageKey))
	}, [snoozesStorageKey])

	useEffect(() => {
		if (!alertsLoaded) return
		setSnoozes((currentSnoozes) => {
			const prunedSnoozes = pruneAlertSnoozes(currentSnoozes, alertKeys, now)
			writeAlertSnoozes(localStorage, snoozesStorageKey, prunedSnoozes)
			return prunedSnoozes
		})
	}, [alertKeys, alertsLoaded, now, snoozesStorageKey])

	useEffect(() => {
		const nextExpiry = Object.values(snoozes)
			.filter((snoozedUntil) => isAlertSnoozed(snoozedUntil, now))
			.sort((a, b) => a - b)[0]
		if (!nextExpiry) return
		const timeout = window.setTimeout(() => setNow(Date.now()), Math.min(Math.max(0, nextExpiry - now), 2_147_483_647))
		return () => window.clearTimeout(timeout)
	}, [now, snoozes])

	function dismissAlert(alert: AlertRecord) {
		const dismissedAt = Date.now()
		const key = alertSnoozeKey(alert)
		setSnoozes((currentSnoozes) => {
			const nextSnoozes = pruneAlertSnoozes(currentSnoozes, alertKeys, dismissedAt)
			nextSnoozes[key] = getAlertSnoozedUntil(dismissedAt, readAlertSnoozeMinutes(localStorage, minutesStorageKey))
			writeAlertSnoozes(localStorage, snoozesStorageKey, nextSnoozes)
			return nextSnoozes
		})
	}

	function restoreSnoozedAlerts() {
		setSnoozes({})
		writeAlertSnoozes(localStorage, snoozesStorageKey, {})
	}

	if (activeAlerts.length === 0 && snoozedCount === 0) {
		return null
	}
	return (
		<Card>
			<CardHeader
				className={cn(
					"px-2 sm:px-6",
					activeAlerts.length > 0 ? "pb-4 max-sm:pt-5 max-sm:pb-1" : "py-3"
				)}
			>
				<div className="px-2 sm:px-1 flex flex-wrap items-center justify-between gap-2">
					<CardTitle className={cn(activeAlerts.length === 0 && "text-sm font-medium text-muted-foreground")}>
						<Trans>Alerts</Trans>
						{activeAlerts.length > 0 && (
							<span className="ms-2 inline-flex items-center rounded-full bg-red-500/10 px-2 py-0.5 text-xs font-medium tabular-nums text-red-600 dark:text-red-400">
								{activeAlerts.length}
							</span>
						)}
					</CardTitle>
					{snoozedCount > 0 && (
						<Button
							type="button"
							variant="ghost"
							size="sm"
							className="h-7 px-2 text-xs text-muted-foreground hover:text-foreground"
							onClick={restoreSnoozedAlerts}
						>
							<Trans>Restore snoozed ({snoozedCount})</Trans>
						</Button>
					)}
				</div>
			</CardHeader>
			{activeAlerts.length > 0 && (
				<CardContent className="max-sm:p-2">
					<div className="grid sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4 gap-3">
						{activeAlerts.map((alert) => {
							const info = alertInfo[alert.name as keyof typeof alertInfo]
							const isStatusAlert = alert.name === "Status"
							const statusInfo = isStatusAlert ? systems[alert.system]?.status_info?.trim() : ""
							return (
								<Alert
									key={alert.id}
									className={cn(
										"hover:-translate-y-px duration-200 border-foreground/10 border-s-[3px] hover:shadow-md shadow-black/5 pe-11",
										isStatusAlert
											? "border-s-red-500 bg-red-500/[0.04]"
											: "border-s-amber-500 bg-amber-500/[0.04]"
									)}
								>
									<info.icon
										className={cn(
											"h-4 w-4",
											isStatusAlert ? "text-red-600 dark:text-red-400" : "text-amber-600 dark:text-amber-400"
										)}
									/>
									<AlertTitle>
										{systems[alert.system]?.name} {info.name()}
									</AlertTitle>
									<AlertDescription>
										{isStatusAlert ? (
											<div className="grid gap-0.5 min-w-0">
												<span>
													<Trans>Connection is down</Trans>
												</span>
												{statusInfo && (
													<span className="truncate text-xs text-muted-foreground" title={statusInfo}>
														{statusInfo}
													</span>
												)}
											</div>
										) : info.invert ? (
											<Trans>
												Below {alert.value}
												{info.unit} in last <Plural value={alert.min} one="# minute" other="# minutes" />
											</Trans>
										) : (
											<Trans>
												Exceeds {alert.value}
												{info.unit} in last <Plural value={alert.min} one="# minute" other="# minutes" />
											</Trans>
										)}
									</AlertDescription>
									<Link
										href={getSystemPath(alert.system)}
										className="absolute inset-0 w-full h-full"
										aria-label="View system"
									></Link>
									<AlertDismissButton label={t`Dismiss alert`} onDismiss={() => dismissAlert(alert)} />
								</Alert>
							)
						})}
					</div>
				</CardContent>
			)}
		</Card>
	)
}
