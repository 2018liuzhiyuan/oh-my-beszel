//go:build testing

package hub_test

import (
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/henrygd/beszel/internal/records"
	"github.com/henrygd/beszel/internal/tests"
	"github.com/pocketbase/dbx"
	"github.com/pocketbase/pocketbase/apis"
	"github.com/pocketbase/pocketbase/core"
	"github.com/pocketbase/pocketbase/tools/types"
	"github.com/stretchr/testify/require"
)

func TestRetentionSettingsAPI(t *testing.T) {
	app, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer app.Cleanup()
	_ = app.StartHub()
	router, err := apis.NewRouter(app.TestApp)
	require.NoError(t, err)
	mux, err := router.BuildMux()
	require.NoError(t, err)
	user := func(role string) *core.Record {
		rec, err := tests.CreateUserWithRole(app, role+"@example.com", "password123", role)
		require.NoError(t, err)
		return rec
	}
	admin, member, ro := user("admin"), user("user"), user("readonly")
	request := func(auth *core.Record, id, body string, status int) map[string]any {
		t.Helper()
		method, url := "POST", "/api/collections/user_settings/records"
		if id != "" {
			method = "PATCH"
			url += "/" + id
		}
		req := httptest.NewRequest(method, url, strings.NewReader(body))
		req.Header.Set("Content-Type", "application/json")
		token, err := auth.NewAuthToken()
		require.NoError(t, err)
		req.Header.Set("Authorization", token)
		out := httptest.NewRecorder()
		mux.ServeHTTP(out, req)
		require.Equal(t, status, out.Code, "%s %s %s: %s", auth.GetString("role"), method, body, out.Body.String())
		var result map[string]any
		require.NoError(t, json.Unmarshal(out.Body.Bytes(), &result))
		return result
	}
	create := func(u *core.Record, settings string, status int) map[string]any {
		t.Helper()
		return request(u, "", fmt.Sprintf(`{"user":%q%s}`, u.Id, settings), status)
	}
	for _, u := range []*core.Record{member, ro} {
		create(u, `,"settings":{"retentionDays":30}`, 403)
		rec := create(u, "", 200)
		id := rec["id"].(string)
		require.NotContains(t, rec["settings"], "retentionDays")
		request(u, id, fmt.Sprintf(`{"user":%q}`, admin.Id), 404)
		request(u, id, `{"settings":{"retentionDays":1}}`, 403)
		request(u, id, `{"settings":{"chartTime":"24h"}}`, 200)
		old, err := app.FindRecordById("user_settings", id)
		require.NoError(t, err)
		old.Set("settings", map[string]any{"retentionDays": 30})
		require.NoError(t, app.Save(old))
		request(u, id, `{"settings":{"retentionDays":null}}`, 403)
		request(u, id, `{"settings":{"retentionDays":29}}`, 403)
		request(u, id, `{"settings":{"retentionDays":30,"chartTime":"1h"}}`, 200)
		saved := request(u, id, `{"settings":{"chartTime":"12h"}}`, 200)
		require.Equal(t, 30., saved["settings"].(map[string]any)["retentionDays"])
		require.Equal(t, 7, records.ResolveRetentionDays(app))
	}
	invalid := []string{"null", "true", "42", `"bad"`, "[]"}
	for _, v := range []string{"0", "-1", "366", "1.5", `"1"`, "true", "[]", "{}", "NaN"} {
		invalid = append(invalid, `{"retentionDays":`+v+"}")
	}
	for _, v := range invalid {
		create(admin, `,"settings":`+v, 400)
	}
	sys, err := tests.CreateRecord(app, "systems", map[string]any{"name": "cleanup", "host": "localhost", "port": "45876", "status": "paused", "users": []string{admin.Id}})
	require.NoError(t, err)
	seed := func(age time.Duration) string {
		r, err := tests.CreateRecord(app, "system_stats", map[string]any{"system": sys.Id, "type": "480m", "stats": map[string]any{"cpu": 10}})
		require.NoError(t, err)
		r.SetRaw("created", time.Now().UTC().Add(-age).Format(types.DefaultDateLayout))
		require.NoError(t, app.SaveNoValidate(r))
		return r.Id
	}
	waitDeleted := func(id string) {
		t.Helper()
		require.Eventually(t, func() bool {
			n, err := app.CountRecords("system_stats", dbx.HashExp{"id": id})
			return err == nil && n == 0
		}, 5*time.Second, 10*time.Millisecond)
	}
	stale := seed(31 * 24 * time.Hour)
	rec := create(admin, `,"settings":{"retentionDays":30,"unitNet":1}`, 200)
	id := rec["id"].(string)
	waitDeleted(stale)
	require.Equal(t, 1., rec["settings"].(map[string]any)["unitNet"])
	for _, v := range invalid {
		request(admin, id, `{"settings":`+v+"}", 400)
	}
	stale = seed(31 * 24 * time.Hour)
	for _, body := range []string{"{}", `{"settings":{"chartTime":"24h"}}`} {
		saved := request(admin, id, body, 200)
		require.Equal(t, 30., saved["settings"].(map[string]any)["retentionDays"])
	}
	require.Never(t, func() bool { _, err := app.FindRecordById("system_stats", stale); return err != nil }, 150*time.Millisecond, 10*time.Millisecond)
	request(admin, id, `{"settings":{"retentionDays":365}}`, 200)
	require.Equal(t, 365, records.ResolveRetentionDays(app))
	request(admin, id, `{"settings":{"retentionDays":1}}`, 200)
	waitDeleted(stale)
	require.Equal(t, 1, records.ResolveRetentionDays(app))
	stale = seed(10 * 24 * time.Hour)
	request(admin, id, `{"settings":{"retentionDays":null}}`, 200)
	waitDeleted(stale)
	require.Equal(t, 7, records.ResolveRetentionDays(app))
}
