//go:build testing

package records_test

import (
	"fmt"
	"testing"
	"time"

	"github.com/henrygd/beszel/internal/records"
	"github.com/henrygd/beszel/internal/tests"
	"github.com/pocketbase/dbx"
	"github.com/pocketbase/pocketbase/tools/types"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestRetentionDaysCleanup(t *testing.T) {
	hub, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer hub.Cleanup()

	user, err := tests.CreateUserWithRole(hub, "retention@example.com", "testtesttest", "admin")
	require.NoError(t, err)
	nonAdmin, err := tests.CreateUserWithRole(hub, "member@example.com", "testtesttest", "user")
	require.NoError(t, err)
	// A non-admin settings row carrying retentionDays must never pin admin cleanup.
	_, err = tests.CreateRecord(hub, "user_settings", map[string]any{
		"user":     nonAdmin.Id,
		"settings": map[string]any{"chartTime": "1h", "retentionDays": 30},
	})
	require.NoError(t, err)

	// Default retention is 7 days when unset.
	assert.Equal(t, records.DefaultRetentionDays, records.ResolveRetentionDays(hub))

	system, err := tests.CreateRecord(hub, "systems", map[string]any{
		"name":   "ret-sys",
		"host":   "localhost",
		"port":   "45876",
		"status": "up",
		"users":  []string{user.Id},
	})
	require.NoError(t, err)

	now := time.Now().UTC()
	createStat := func(recType string, age time.Duration) string {
		rec, err := tests.CreateRecord(hub, "system_stats", map[string]any{
			"system": system.Id,
			"type":   recType,
			"stats":  `{"cpu": 10.0, "mem": 100}`,
		})
		require.NoError(t, err)
		rec.SetRaw("created", now.Add(-age).Format(types.DefaultDateLayout))
		require.NoError(t, hub.SaveNoValidate(rec))
		return rec.Id
	}

	// Set retentionDays = 3 and verify 120m/480m and alerts_history honor it.
	settingsRec, err := tests.CreateRecord(hub, "user_settings", map[string]any{
		"user":     user.Id,
		"settings": map[string]any{"chartTime": "1h", "retentionDays": 3},
	})
	require.NoError(t, err)
	assert.Equal(t, 3, records.ResolveRetentionDays(hub))

	keep480 := createStat("480m", 2*24*time.Hour)
	drop480 := createStat("480m", 4*24*time.Hour)
	keep120 := createStat("120m", 2*24*time.Hour)
	drop120 := createStat("120m", 4*24*time.Hour)

	oldAlert, err := tests.CreateRecord(hub, "alerts_history", map[string]any{
		"user":   user.Id,
		"name":   "CPU",
		"value":  90,
		"system": system.Id,
	})
	require.NoError(t, err)
	oldAlert.SetRaw("created", now.Add(-4*24*time.Hour).Format(types.DefaultDateLayout))
	require.NoError(t, hub.SaveNoValidate(oldAlert))

	freshAlert, err := tests.CreateRecord(hub, "alerts_history", map[string]any{
		"user":   user.Id,
		"name":   "CPU",
		"value":  80,
		"system": system.Id,
	})
	require.NoError(t, err)
	freshAlert.SetRaw("created", now.Add(-24*time.Hour).Format(types.DefaultDateLayout))
	require.NoError(t, hub.SaveNoValidate(freshAlert))

	records.NewRecordManager(hub).DeleteOldRecords()

	_, err = hub.FindRecordById("system_stats", keep480)
	assert.NoError(t, err)
	_, err = hub.FindRecordById("system_stats", drop480)
	assert.Error(t, err)
	_, err = hub.FindRecordById("system_stats", keep120)
	assert.NoError(t, err)
	_, err = hub.FindRecordById("system_stats", drop120)
	assert.Error(t, err)
	_, err = hub.FindRecordById("alerts_history", freshAlert.Id)
	assert.NoError(t, err)
	_, err = hub.FindRecordById("alerts_history", oldAlert.Id)
	assert.Error(t, err)

	// Set retentionDays = 30 and verify 15-day 480m record is retained.
	settingsRec.Set("settings", map[string]any{"chartTime": "1h", "retentionDays": 30})
	require.NoError(t, hub.SaveNoValidate(settingsRec))
	assert.Equal(t, 30, records.ResolveRetentionDays(hub))

	keep15d := createStat("480m", 15*24*time.Hour)
	drop35d := createStat("480m", 35*24*time.Hour)
	require.NoError(t, records.DeleteOldSystemStats(hub))

	_, err = hub.FindRecordById("system_stats", keep15d)
	assert.NoError(t, err)
	_, err = hub.FindRecordById("system_stats", drop35d)
	assert.Error(t, err)
}

func TestRetentionResolution(t *testing.T) {
	app, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer app.Cleanup()
	set := func(i int, role string) func(string) {
		user, err := tests.CreateUserWithRole(app, fmt.Sprintf("role%d@example.com", i), "testtesttest", role)
		require.NoError(t, err)
		rec, err := tests.CreateRecord(app, "user_settings", map[string]any{"user": user.Id, "settings": map[string]any{"chartTime": "1h"}})
		require.NoError(t, err)
		return func(raw string) {
			t.Helper()
			_, err := app.DB().NewQuery("UPDATE user_settings SET settings={:raw} WHERE id={:id}").Bind(dbx.Params{"raw": raw, "id": rec.Id}).Execute()
			require.NoError(t, err)
		}
	}
	first, second := set(1, "admin"), set(2, "admin")
	set(3, "user")(`{"retentionDays":365}`)
	set(4, "readonly")(`{"retentionDays":365}`)
	first(`{"retentionDays":1}`)
	for _, raw := range []string{"", "{", "null", "[]", "{}", `{"RetentionDays":365}`, `{"retentionDays":null}`, `{"retentionDays":0}`, `{"retentionDays":366}`, `{"retentionDays":3.2}`, `{"retentionDays":"7"}`, `{"retentionDays":true}`} {
		second(raw)
		require.Equal(t, 1, records.ResolveRetentionDays(app), raw)
	}
	second(`{"retentionDays":30.0}`)
	require.Equal(t, 30, records.ResolveRetentionDays(app))
	first(`{"retentionDays":365}`)
	require.Equal(t, 365, records.ResolveRetentionDays(app))
	first("null")
	second("{}")
	require.Equal(t, 7, records.ResolveRetentionDays(app))
}

func TestRetentionAlertAgeBeforeCount(t *testing.T) {
	app, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer app.Cleanup()
	for i, n := range []int{3, 4} {
		user, err := tests.CreateUser(app, fmt.Sprintf("alerts%d@example.com", i), "password123")
		require.NoError(t, err)
		sys, err := tests.CreateRecord(app, "systems", map[string]any{"name": fmt.Sprintf("alerts%d", i), "host": "localhost", "port": "45876", "users": []string{user.Id}})
		require.NoError(t, err)
		var ids []string
		for j := range n + 1 {
			age := time.Duration(j+1) * time.Hour
			if j == n {
				age = 8 * 24 * time.Hour
			}
			r, err := tests.CreateRecord(app, "alerts_history", map[string]any{"user": user.Id, "name": "CPU", "value": 90, "system": sys.Id})
			require.NoError(t, err)
			r.SetRaw("created", time.Now().UTC().Add(-age).Format(types.DefaultDateLayout))
			require.NoError(t, app.SaveNoValidate(r))
			ids = append(ids, r.Id)
		}
		require.NoError(t, records.DeleteOldAlertsHistory(app, 2, 3))
		want := n
		if n > 3 {
			want = 2
		}
		for j, id := range ids {
			count, err := app.CountRecords("alerts_history", dbx.HashExp{"id": id})
			require.NoError(t, err)
			require.Equal(t, j < want, count == 1, "n=%d index=%d", n, j)
		}
	}
}
