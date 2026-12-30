package records

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"time"

	"github.com/pocketbase/dbx"
	"github.com/pocketbase/pocketbase/core"
	"github.com/pocketbase/pocketbase/tools/types"
)

const (
	// DefaultRetentionDays is the default automatic cleanup window in days.
	DefaultRetentionDays = 7
	// MinRetentionDays is the minimum allowed cleanup window in days.
	MinRetentionDays = 1
	// MaxRetentionDays is the maximum allowed cleanup window in days.
	MaxRetentionDays = 365
)

// ResolveRetentionDays reads admin user_settings and returns the effective global
// retention window in days. Non-admin settings are ignored so user defaults can
// never pin or override an administrator's cleanup window. Falls back to
// DefaultRetentionDays (7) when unset.
func ResolveRetentionDays(app core.App) int {
	days, _ := resolveRetentionDays(app)
	return days
}

func resolveRetentionDays(app core.App) (int, error) {
	var rows []struct {
		Settings string `db:"settings"`
	}
	err := app.DB().NewQuery(
		"SELECT COALESCE(us.settings,'') AS settings FROM user_settings us JOIN users u ON u.id = us.user WHERE u.role = 'admin'",
	).All(&rows)
	if err != nil {
		return DefaultRetentionDays, err
	}
	maxDays := 0
	for _, row := range rows {
		if row.Settings == "" {
			continue
		}
		var parsed map[string]any
		if err := json.Unmarshal([]byte(row.Settings), &parsed); err != nil {
			continue
		}
		value, ok := parsed["retentionDays"].(float64)
		if !ok || value != float64(int(value)) {
			continue
		}
		days := int(value)
		if days < MinRetentionDays || days > MaxRetentionDays {
			continue
		}
		if days > maxDays {
			maxDays = days
		}
	}
	if maxDays == 0 {
		return DefaultRetentionDays, nil
	}
	return maxDays, nil
}

// Delete old records
func (rm *RecordManager) DeleteOldRecords() {
	// Pocketbase cron does not handle errors, log them here.
	err := rm.app.RunInTransaction(func(txApp core.App) error {
		err := deleteOldSystemStats(txApp)
		if err != nil {
			slog.Error("Error deleting old system stats", "err", err)
		}
		err = deleteOldContainerRecords(txApp)
		if err != nil {
			slog.Error("Error deleting old container records", "err", err)
		}
		err = deleteOldSystemdServiceRecords(txApp)
		if err != nil {
			slog.Error("Error deleting old systemd service records", "err", err)
		}
		err = deleteOldAlertsHistory(txApp, 200, 250)
		if err != nil {
			slog.Error("Error deleting old alerts history", "err", err)
		}
		err = deleteOldQuietHours(txApp)
		if err != nil {
			slog.Error("Error deleting old quiet hours", "err", err)
		}
		return nil
	})
	if err != nil {
		slog.Error("Failed to commit record cleanup", "err", err)
	}
}

// Delete old alerts history records exceeding retentionDays or count thresholds.
func deleteOldAlertsHistory(app core.App, countToKeep, countBeforeDeletion int) error {
	db := app.DB()
	days, err := resolveRetentionDays(app)
	if err != nil {
		return err
	}
	maxAge := time.Duration(days) * 24 * time.Hour
	cutoff := time.Now().UTC().Add(-maxAge)
	if _, err := db.NewQuery("DELETE FROM alerts_history WHERE created < {:cutoff}").Bind(dbx.Params{"cutoff": cutoff.Format(types.DefaultDateLayout)}).Execute(); err != nil {
		return err
	}
	var users []struct {
		Id string `db:"user"`
	}
	err = db.NewQuery("SELECT user, COUNT(*) as count FROM alerts_history GROUP BY user HAVING count > {:countBeforeDeletion}").Bind(dbx.Params{"countBeforeDeletion": countBeforeDeletion}).All(&users)
	if err != nil {
		return err
	}
	for _, user := range users {
		_, err = db.NewQuery("DELETE FROM alerts_history WHERE user = {:user} AND id NOT IN (SELECT id FROM alerts_history WHERE user = {:user} ORDER BY created DESC, id DESC LIMIT {:countToKeep})").Bind(dbx.Params{"user": user.Id, "countToKeep": countToKeep}).Execute()
		if err != nil {
			return err
		}
	}
	return nil
}

// Deletes system_stats records older than what is displayed in the UI or older
// than the configured retentionDays (default 7 days).
func deleteOldSystemStats(app core.App) error {
	// Collections to process
	collections := [2]string{"system_stats", "container_stats"}

	days, err := resolveRetentionDays(app)
	if err != nil {
		return err
	}
	maxAge := time.Duration(days) * 24 * time.Hour

	// Record types and their retention periods
	type RecordDeletionData struct {
		recordType string
		retention  time.Duration
	}
	recordData := []RecordDeletionData{
		{recordType: "1m", retention: min(time.Hour, maxAge)},        // up to 1 hour
		{recordType: "10m", retention: min(12*time.Hour, maxAge)},    // up to 12 hours
		{recordType: "20m", retention: min(24*time.Hour, maxAge)},    // up to 1 day
		{recordType: "120m", retention: min(7*24*time.Hour, maxAge)}, // up to 7 days
		{recordType: "480m", retention: maxAge},                      // retentionDays (default 7 days)
	}

	now := time.Now().UTC()

	for _, collection := range collections {
		// Build the WHERE clause
		var conditionParts []string
		var params dbx.Params = make(map[string]any)
		for i := range recordData {
			rd := recordData[i]
			// Create parameterized condition for this record type
			dateParam := fmt.Sprintf("date%d", i)
			conditionParts = append(conditionParts, fmt.Sprintf("(type = '%s' AND created < {:%s})", rd.recordType, dateParam))
			params[dateParam] = now.Add(-rd.retention).Format(types.DefaultDateLayout)
		}
		// Combine conditions with OR
		conditionStr := strings.Join(conditionParts, " OR ")
		// Construct and execute the full raw query
		rawQuery := fmt.Sprintf("DELETE FROM %s WHERE %s", collection, conditionStr)
		if _, err := app.DB().NewQuery(rawQuery).Bind(params).Execute(); err != nil {
			return fmt.Errorf("failed to delete from %s: %v", collection, err)
		}
	}
	return nil
}

// Deletes systemd service records that haven't been updated in the last 20 minutes
func deleteOldSystemdServiceRecords(app core.App) error {
	now := time.Now().UTC()
	twentyMinutesAgo := now.Add(-20 * time.Minute)

	// Delete systemd service records where updated < twentyMinutesAgo
	_, err := app.DB().NewQuery("DELETE FROM systemd_services WHERE updated < {:updated}").Bind(dbx.Params{"updated": twentyMinutesAgo.UnixMilli()}).Execute()
	if err != nil {
		return fmt.Errorf("failed to delete old systemd service records: %v", err)
	}

	return nil
}

// Deletes container records that haven't been updated in the last 10 minutes
func deleteOldContainerRecords(app core.App) error {
	now := time.Now().UTC()
	tenMinutesAgo := now.Add(-10 * time.Minute)

	// Delete container records where updated < tenMinutesAgo
	_, err := app.DB().NewQuery("DELETE FROM containers WHERE updated < {:updated}").Bind(dbx.Params{"updated": tenMinutesAgo.UnixMilli()}).Execute()
	if err != nil {
		return fmt.Errorf("failed to delete old container records: %v", err)
	}

	return nil
}

// Deletes old quiet hours records where end date has passed
func deleteOldQuietHours(app core.App) error {
	now := time.Now().UTC()
	_, err := app.DB().NewQuery("DELETE FROM quiet_hours WHERE type = 'one-time' AND end < {:now}").Bind(dbx.Params{"now": now}).Execute()
	if err != nil {
		return err
	}

	return nil
}
