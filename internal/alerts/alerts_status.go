package alerts

import (
	"fmt"
	"strings"
	"time"

	"github.com/pocketbase/pocketbase/core"
)

type alertInfo struct {
	systemName string
	systemID   string
	reason     string
	alertData  CachedAlertData
	expireTime time.Time
	timer      *time.Timer
}

// Stop cancels all pending status alert timers.
func (am *AlertManager) Stop() {
	am.stopOnce.Do(func() {
		am.lifecycleMu.Lock()
		am.stopped = true
		am.pendingAlerts.Range(func(key, value any) bool {
			info := value.(*alertInfo)
			if info.timer != nil {
				info.timer.Stop()
			}
			am.pendingAlerts.Delete(key)
			return true
		})
		shouldWait := am.activeWork > 0
		am.lifecycleMu.Unlock()
		if shouldWait {
			am.lifecycleWG.Wait()
		}
	})
}

// HandleStatusAlerts manages the logic when system status changes.
func (am *AlertManager) HandleStatusAlerts(newStatus string, systemRecord *core.Record) error {
	if newStatus != "up" && newStatus != "down" {
		return nil
	}

	alerts := am.alertsCache.GetAlertsByName(systemRecord.Id, "Status")
	if len(alerts) == 0 {
		return nil
	}

	systemName := systemRecord.GetString("name")
	if newStatus == "down" {
		am.handleSystemDown(systemRecord, alerts)
	} else {
		am.handleSystemUp(systemName, alerts)
	}
	return nil
}

// handleSystemDown manages the logic when a system status changes to "down". It schedules pending alerts for each alert record.
func (am *AlertManager) handleSystemDown(systemRecord *core.Record, alerts []CachedAlertData) {
	am.statusMu.Lock()
	defer am.statusMu.Unlock()
	// Confirm the system still exists and is down so a delayed down event cannot
	// re-arm a pending timer after a concurrent recovery, pause, or deletion.
	record, err := am.hub.FindRecordById("systems", systemRecord.Id)
	if err != nil || record.GetString("status") != "down" {
		return
	}
	for _, alertData := range alerts {
		min := max(1, int(alertData.Min))
		am.schedulePendingStatusAlert(
			systemRecord.Id,
			systemRecord.GetString("name"),
			systemRecord.GetString("status_info"),
			alertData,
			time.Duration(min)*time.Minute,
		)
	}
}

// schedulePendingStatusAlert sets up a timer to send a "down" alert after the specified delay if the system is still down.
// It returns true if an alert was scheduled, or false if an alert was already pending for the given alert record.
func (am *AlertManager) schedulePendingStatusAlert(systemID, systemName, reason string, alertData CachedAlertData, delay time.Duration) bool {
	am.lifecycleMu.Lock()
	defer am.lifecycleMu.Unlock()
	if am.stopped {
		return false
	}

	alert := &alertInfo{
		systemName: systemName,
		systemID:   systemID,
		reason:     reason,
		alertData:  alertData,
		expireTime: time.Now().Add(delay),
	}

	storedAlert, loaded := am.pendingAlerts.LoadOrStore(alertData.Id, alert)
	if loaded {
		return false
	}

	stored := storedAlert.(*alertInfo)
	stored.timer = time.AfterFunc(time.Until(stored.expireTime), func() {
		am.runAsync(func() {
			am.processPendingAlert(alertData.Id)
		})
	})
	return true
}

// handleSystemUp manages the logic when a system status changes to "up".
// It cancels any pending alerts and sends "up" alerts.
func (am *AlertManager) handleSystemUp(systemName string, alerts []CachedAlertData) {
	var toNotify []CachedAlertData
	am.statusMu.Lock()
	for _, alertData := range alerts {
		// Cancel any pending timer first, then inspect the latest cached state
		// under statusMu so a concurrent processPendingAlert cannot leave triggered=true.
		hadPending := am.cancelPendingAlert(alertData.Id)
		if latest, ok := am.alertsCache.Refresh(alertData); ok {
			alertData = latest
		}
		if hadPending && !alertData.Triggered {
			continue
		}
		if !alertData.Triggered {
			continue
		}
		if err := am.setAlertTriggered(alertData, false); err != nil {
			am.hub.Logger().Error("Failed to clear status alert", "err", err)
			continue
		}
		toNotify = append(toNotify, alertData)
	}
	am.statusMu.Unlock()

	for _, alertData := range toNotify {
		if err := am.sendStatusAlertNotification("up", systemName, "", alertData); err != nil {
			am.hub.Logger().Error("Failed to send alert", "err", err)
		}
	}
}

// cancelPendingAlert stops the timer and removes the pending alert for the given alert ID. Returns true if a pending alert was found and cancelled.
func (am *AlertManager) cancelPendingAlert(alertID string) bool {
	value, loaded := am.pendingAlerts.LoadAndDelete(alertID)
	if !loaded {
		return false
	}

	info := value.(*alertInfo)
	if info.timer != nil {
		info.timer.Stop()
	}
	return true
}

// CancelPendingStatusAlerts cancels all pending status alert timers for a given system.
// This is called when a system is paused to prevent delayed alerts from firing.
func (am *AlertManager) CancelPendingStatusAlerts(systemID string) {
	am.pendingAlerts.Range(func(key, value any) bool {
		info := value.(*alertInfo)
		if info.alertData.SystemID == systemID {
			am.cancelPendingAlert(key.(string))
		}
		return true
	})
}

// processPendingAlert sends a "down" alert if the pending alert has expired and the system is still down.
func (am *AlertManager) processPendingAlert(alertID string) {
	value, loaded := am.pendingAlerts.LoadAndDelete(alertID)
	if !loaded {
		return
	}

	info := value.(*alertInfo)
	am.statusMu.Lock()
	refreshedAlertData, ok := am.alertsCache.Refresh(info.alertData)
	if !ok || refreshedAlertData.Triggered {
		am.statusMu.Unlock()
		return
	}
	// Verify the system still exists and is down before firing a delayed down alert,
	// and prefer the freshest failure reason at send time.
	reason := info.reason
	record, err := am.hub.FindRecordById("systems", info.systemID)
	if err != nil || record.GetString("status") != "down" {
		am.statusMu.Unlock()
		return
	}
	if fresh := record.GetString("status_info"); fresh != "" {
		reason = fresh
	}
	if err := am.setAlertTriggered(refreshedAlertData, true); err != nil {
		am.statusMu.Unlock()
		am.hub.Logger().Error("Failed to trigger status alert", "err", err)
		return
	}
	am.statusMu.Unlock()

	if err := am.sendStatusAlertNotification("down", info.systemName, reason, refreshedAlertData); err != nil {
		am.hub.Logger().Error("Failed to send alert", "err", err)
	}
}

// sendStatusAlertNotification dispatches a status alert ("up" or "down") after its triggered flag has been committed.
func (am *AlertManager) sendStatusAlertNotification(alertStatus string, systemName string, reason string, alertData CachedAlertData) error {
	var emoji string
	if alertStatus == "up" {
		emoji = "✅" // Green checkmark emoji
	} else {
		emoji = "🔴" // Red alert emoji
	}
	title := fmt.Sprintf("Connection to %s is %s %v", systemName, alertStatus, emoji)
	message := strings.TrimSuffix(title, emoji)
	if reason = strings.TrimSpace(reason); reason != "" {
		message += "\n" + reason
	}

	// Get system ID for the link
	systemID := alertData.SystemID

	return am.SendAlert(AlertMessageData{
		UserID:   alertData.UserID,
		SystemID: systemID,
		Title:    title,
		Message:  message,
		Link:     am.hub.MakeLink("system", systemID),
		LinkText: "View " + systemName,
	})
}

// resolveStatusAlerts resolves any triggered status alerts that weren't resolved
// when system came up, paused, or returned to pending (https://github.com/henrygd/beszel/issues/1052).
func resolveStatusAlerts(app core.App) error {
	db := app.DB()
	// Find all active status alerts where the system is not down
	var alertIds []string
	err := db.NewQuery(`
		SELECT a.id 
		FROM alerts a
		JOIN systems s ON a.system = s.id
		WHERE a.name = 'Status' 
		AND a.triggered = true
		AND s.status IN ('up', 'paused', 'pending')
	`).Column(&alertIds)
	if err != nil {
		return err
	}
	// resolve all matching alert records; continue past individual failures
	var firstErr error
	for _, alertId := range alertIds {
		alert, err := app.FindRecordById("alerts", alertId)
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		alert.Set("triggered", false)
		if err := app.Save(alert); err != nil {
			if firstErr == nil {
				firstErr = err
			}
		}
	}
	return firstErr
}

// restorePendingStatusAlerts re-queues untriggered status alerts for systems that
// are still down after a hub restart. This rebuilds the lost in-memory timer state.
func (am *AlertManager) restorePendingStatusAlerts() error {
	type pendingStatusAlert struct {
		AlertID    string `db:"alert_id"`
		SystemID   string `db:"system_id"`
		SystemName string `db:"system_name"`
		StatusInfo string `db:"status_info"`
	}

	var pending []pendingStatusAlert
	err := am.hub.DB().NewQuery(`
		SELECT a.id AS alert_id, a.system AS system_id, s.name AS system_name, s.status_info AS status_info
		FROM alerts a
		JOIN systems s ON a.system = s.id
		WHERE a.name = 'Status'
		AND a.triggered = false
		AND s.status = 'down'
	`).All(&pending)
	if err != nil {
		return err
	}

	// Make sure cache is populated before trying to restore pending alerts
	_ = am.alertsCache.PopulateFromDB(false)

	for _, item := range pending {
		alertData, ok := am.alertsCache.GetAlert(item.SystemID, item.AlertID)
		if !ok {
			continue
		}
		min := max(1, int(alertData.Min))
		am.schedulePendingStatusAlert(item.SystemID, item.SystemName, item.StatusInfo, alertData, time.Duration(min)*time.Minute)
	}

	return nil
}
