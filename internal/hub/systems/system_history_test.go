//go:build testing

package systems_test

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/henrygd/beszel/internal/common"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/hub/systems"
	"github.com/henrygd/beszel/internal/tests"
	"github.com/pocketbase/dbx"
	"github.com/pocketbase/pocketbase/tools/types"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestSaveBackfilledHistoryIdempotentAndAggregated(t *testing.T) {
	hub, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer hub.Cleanup()

	user, err := tests.CreateUser(hub, "hist@example.com", "testtesttest")
	require.NoError(t, err)
	sysRec, err := tests.CreateRecord(hub, "systems", map[string]any{
		"name":   "hist-sys",
		"host":   "localhost",
		"port":   "45876",
		"status": "up",
		"users":  []string{user.Id},
	})
	require.NoError(t, err)

	now := time.Date(2026, 12, 24, 16, 0, 0, 0, time.UTC)
	samples := []common.HistorySample{
		{Ts: now.Add(-6 * time.Hour).Unix(), Stats: system.Stats{Cpu: 20}},
		{Ts: now.Add(-6*time.Hour + 60*time.Second).Unix(), Stats: system.Stats{Cpu: 40}},
		{Ts: now.Add(-30 * time.Minute).Unix(), Stats: system.Stats{Cpu: 60}},
		{Ts: now.Add(-20 * time.Minute).Unix(), Stats: system.Stats{Cpu: 80}},
	}

	inserted, err := systems.SaveBackfilledHistory(hub, sysRec.Id, samples, now)
	require.NoError(t, err)
	assert.Greater(t, inserted, 0)

	// Older than 1h samples should NOT create 1m records, only coarser buckets.
	recs1m, err := hub.FindRecordsByFilter("system_stats", "system = {:s} && type = '1m'", "", 10, 0, map[string]any{"s": sysRec.Id})
	require.NoError(t, err)
	assert.Len(t, recs1m, 2)

	recs20m, err := hub.FindRecordsByFilter("system_stats", "system = {:s} && type = '20m'", "", 10, 0, map[string]any{"s": sysRec.Id})
	require.NoError(t, err)
	assert.NotEmpty(t, recs20m)

	recs120m, err := hub.FindRecordsByFilter("system_stats", "system = {:s} && type = '120m'", "", 10, 0, map[string]any{"s": sysRec.Id})
	require.NoError(t, err)
	assert.NotEmpty(t, recs120m)

	// Running backfill a second time with the same samples must be idempotent.
	insertedAgain, err := systems.SaveBackfilledHistory(hub, sysRec.Id, samples, now)
	require.NoError(t, err)
	assert.Equal(t, 0, insertedAgain)
}

func TestHistoryGapPaging(t *testing.T) {
	now := time.Date(2026, 12, 24, 16, 17, 0, 0, time.UTC)
	end := now.Unix()
	for _, tc := range []struct {
		prev, since int64
		needed      bool
	}{
		{0, end - 86401, true}, {end - 119, end - 119, false}, {end - 120, end - 120, true}, {end - 86400, end - 86400, true}, {end - 90000, end - 86401, true}, {end + 1, end - 86401, true},
	} {
		since, needed := systems.HistoryStart(tc.prev, now)
		require.Equal(t, tc.since, since)
		require.Equal(t, tc.needed, needed)
	}
	calls := 0
	samples, err := systems.FetchHistory(t.Context(), 0, now, func(ctx context.Context, action common.WebSocketAction, req, dest any) error {
		require.Equal(t, common.GetHistory, action)
		_, ok := ctx.Deadline()
		require.True(t, ok)
		q := req.(common.HistoryRequest)
		require.Equal(t, uint16(240), q.Limit)
		page := dest.(*common.HistoryResponse)
		calls++
		if calls == 1 {
			require.Equal(t, end-86401, q.SinceUnixSec)
			page.Samples = []common.HistorySample{{Ts: end - 86401}, {Ts: end - 86400}, {Ts: end - 121}}
			page.HasMore = true
			page.NextSinceUnixSec = end - 121
		} else {
			require.Equal(t, end-121, q.SinceUnixSec)
			page.Samples = []common.HistorySample{{Ts: end - 121}, {Ts: end - 60}, {Ts: end - 59}, {Ts: end + 1}}
		}
		return nil
	})
	require.NoError(t, err)
	require.Equal(t, 2, calls)
	require.Equal(t, []common.HistorySample{{Ts: end - 86400}, {Ts: end - 121}, {Ts: end - 60}}, samples)
	for _, msg := range []string{"Unknown Action: 7", "unsupported action", "timeout"} {
		samples, err := systems.FetchHistory(t.Context(), 0, now, func(context.Context, common.WebSocketAction, any, any) error { return errors.New(msg) })
		require.Empty(t, samples)
		require.Equal(t, msg == "timeout", err != nil)
	}
	ctx, cancel := context.WithCancel(t.Context())
	calls = 0
	_, err = systems.FetchHistory(ctx, 0, now, func(context.Context, common.WebSocketAction, any, any) error { calls++; cancel(); return nil })
	require.ErrorIs(t, err, context.Canceled)
	require.Equal(t, 1, calls)
	for _, delta := range []int64{-1, 0, 1} {
		calls = 0
		_, err := systems.FetchHistory(t.Context(), 0, now, func(_ context.Context, _ common.WebSocketAction, req, dest any) error {
			calls++
			q := req.(common.HistoryRequest)
			page := dest.(*common.HistoryResponse)
			page.Samples = []common.HistorySample{{Ts: q.SinceUnixSec + 1}}
			page.HasMore = true
			page.NextSinceUnixSec = q.SinceUnixSec + delta
			return nil
		})
		require.Error(t, err)
		if delta <= 0 {
			require.Equal(t, 1, calls)
		} else {
			require.LessOrEqual(t, calls, 360)
		}
	}
}

func TestHistoryRejectsInconsistentContinuation(t *testing.T) {
	now := time.Date(2026, 12, 24, 16, 17, 0, 0, time.UTC)
	start := now.Add(-time.Hour).Unix()
	for _, tc := range []struct {
		name    string
		offsets []int64
		cursor  int64
	}{
		{"skips unseen samples", []int64{2, 3}, 4},
		{"replays last sample", []int64{2, 3}, 2},
		{"empty page claims completion", nil, 3600},
		{"stale page claims progress", []int64{1}, 2},
		{"jumps past live boundary", []int64{2}, 3600},
		{"exceeds requested page size", make([]int64, 241), 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			samples, err := systems.FetchHistory(t.Context(), start, now, func(_ context.Context, _ common.WebSocketAction, req, dest any) error {
				calls++
				page := dest.(*common.HistoryResponse)
				switch calls {
				case 1:
					page.Samples = []common.HistorySample{{Ts: start + 1}}
					page.NextSinceUnixSec = start + 1
				case 2:
					require.Equal(t, start+1, req.(common.HistoryRequest).SinceUnixSec)
					for _, offset := range tc.offsets {
						page.Samples = append(page.Samples, common.HistorySample{Ts: start + offset})
					}
					page.NextSinceUnixSec = start + tc.cursor
				default:
					return nil
				}
				page.HasMore = true
				return nil
			})
			require.Error(t, err)
			require.Nil(t, samples, "a failed fetch must not commit a partial window")
			require.Equal(t, 2, calls)
		})
	}
}

func TestHistoryRetryAfterLiveInsert(t *testing.T) {
	app, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer app.Cleanup()
	user, err := tests.CreateUser(app, "retry@example.com", "password123")
	require.NoError(t, err)
	rec, err := tests.CreateRecord(app, "systems", map[string]any{"name": "retry", "host": "localhost", "port": "45876", "users": []string{user.Id}})
	require.NoError(t, err)
	sys := app.GetSystemManager().NewSystem(rec.Id)
	prev := time.Now().UTC().Add(-10 * time.Minute).Truncate(time.Second)
	r, err := tests.CreateRecord(app, "system_stats", map[string]any{"system": rec.Id, "type": "1m", "stats": map[string]any{"cpu": 1}})
	require.NoError(t, err)
	r.SetRaw("created", prev.Format(types.DefaultDateLayout))
	require.NoError(t, app.SaveNoValidate(r))
	since, pending := sys.CheckHistory(func(context.Context, common.WebSocketAction, any, any) error { return context.DeadlineExceeded })
	require.True(t, pending)
	require.Equal(t, prev.Unix(), since)
	_, err = tests.CreateRecord(app, "system_stats", map[string]any{"system": rec.Id, "type": "1m", "stats": map[string]any{"cpu": 2}})
	require.NoError(t, err)
	again, pending := sys.CheckHistory(func(_ context.Context, _ common.WebSocketAction, _ any, dest any) error {
		dest.(*common.HistoryResponse).Samples = []common.HistorySample{{Ts: prev.Unix() + 60, Stats: system.Stats{Cpu: 32}}}
		return nil
	})
	require.Equal(t, since, again)
	require.False(t, pending)
	count, err := app.CountRecords("system_stats", dbx.HashExp{"system": rec.Id, "type": "1m"})
	require.NoError(t, err)
	require.Equal(t, int64(3), count)
}

func TestHistoryBucketBoundaries(t *testing.T) {
	app, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer app.Cleanup()
	user, err := tests.CreateUserWithRole(app, "bucket@example.com", "password123", "admin")
	require.NoError(t, err)
	settings, err := tests.CreateRecord(app, "user_settings", map[string]any{"user": user.Id, "settings": map[string]any{"retentionDays": 1}})
	require.NoError(t, err)
	now := time.Date(2026, 12, 24, 16, 7, 20, 0, time.UTC)
	for _, days := range []int{1, 7, 30} {
		settings.Set("settings", map[string]any{"retentionDays": days})
		require.NoError(t, app.Save(settings))
		rec, err := tests.CreateRecord(app, "systems", map[string]any{"name": fmt.Sprintf("b%d", days), "host": "localhost", "port": "45876", "users": []string{user.Id}})
		require.NoError(t, err)
		for _, spec := range []struct {
			kind  string
			hours int
		}{{"1m", 1}, {"10m", 12}, {"20m", 24}, {"120m", min(168, 24*days)}, {"480m", 24 * days}} {
			cutoff := now.Add(-time.Duration(spec.hours) * time.Hour).Unix()
			samples := []common.HistorySample{
				{Ts: cutoff - 1, Stats: system.Stats{Cpu: 90}},
				{Ts: cutoff, Stats: system.Stats{Cpu: 10}},
				{Ts: cutoff, Stats: system.Stats{Cpu: 99}},
				{Ts: cutoff + 10, Stats: system.Stats{Cpu: 30}},
				{Ts: now.Unix() + 1, Stats: system.Stats{Cpu: 90}},
			}
			_, err = app.DB().NewQuery("DELETE FROM system_stats WHERE system={:id}").Bind(dbx.Params{"id": rec.Id}).Execute()
			require.NoError(t, err)
			var wg sync.WaitGroup
			for range 2 {
				wg.Go(func() { _, err := systems.SaveBackfilledHistory(app, rec.Id, samples, now); assert.NoError(t, err) })
			}
			wg.Wait()
			rows, err := app.FindRecordsByFilter("system_stats", "system={:id} && type={:kind}", "", 0, 0, dbx.Params{"id": rec.Id, "kind": spec.kind})
			require.NoError(t, err)
			require.Len(t, rows, 1, "%d days %s", days, spec.kind)
			var stats system.Stats
			require.NoError(t, rows[0].UnmarshalJSONField("stats", &stats))
			wantTs, wantCpu := cutoff+10, 20.
			if spec.kind == "1m" {
				wantTs, wantCpu = cutoff, 10
			}
			require.Equal(t, wantTs, rows[0].GetDateTime("created").Time().Unix())
			require.Equal(t, wantCpu, stats.Cpu)
		}
	}
}
