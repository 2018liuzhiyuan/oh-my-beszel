//go:build testing

package agent

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"testing"
	"time"

	"github.com/fxamacker/cbor/v2"
	"github.com/henrygd/beszel/internal/common"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/hub/transport"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestHistoryBufferAppendReadAndRollover(t *testing.T) {
	dir := t.TempDir()
	now := time.Date(2026, 12, 24, 12, 30, 0, 0, time.UTC)
	hb, err := newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }

	// Sample older than 24h should be ignored.
	err = hb.Append(common.HistorySample{
		Ts:    now.Add(-25 * time.Hour).Unix(),
		Stats: system.Stats{Cpu: 1},
	})
	require.NoError(t, err)

	// Append samples across two hours.
	t1 := now.Add(-2 * time.Hour).Unix()
	t2 := now.Add(-90 * time.Minute).Unix()
	t3 := now.Add(-30 * time.Minute).Unix()
	require.NoError(t, hb.Append(common.HistorySample{Ts: t1, Stats: system.Stats{Cpu: 10}}))
	require.NoError(t, hb.Append(common.HistorySample{Ts: t1, Stats: system.Stats{Cpu: 99}})) // duplicate skipped
	require.NoError(t, hb.Append(common.HistorySample{Ts: t2, Stats: system.Stats{Cpu: 20}}))
	require.NoError(t, hb.Append(common.HistorySample{Ts: t3, Stats: system.Stats{Cpu: 30}}))

	// Query with limit to verify pagination.
	page1 := hb.ReadSince(0, 2)
	require.Len(t, page1.Samples, 2)
	assert.True(t, page1.HasMore)
	assert.Equal(t, t1, page1.Samples[0].Ts)
	assert.Equal(t, 10.0, page1.Samples[0].Stats.Cpu)
	assert.Equal(t, t2, page1.Samples[1].Ts)
	assert.Equal(t, t2, page1.NextSinceUnixSec)

	page2 := hb.ReadSince(page1.NextSinceUnixSec, 2)
	require.Len(t, page2.Samples, 1)
	assert.False(t, page2.HasMore)
	assert.Equal(t, t3, page2.Samples[0].Ts)
	assert.Equal(t, 30.0, page2.Samples[0].Stats.Cpu)

	// Reload from disk and verify persistence and shard rollover.
	hb2, err := newHistoryBuffer(dir)
	require.NoError(t, err)
	future := now.Add(24 * time.Hour)
	hb2.nowFn = func() time.Time { return future }
	tRoll := future.Add(-2 * time.Hour).Unix() // same UTC hour slot as t1, next day
	require.NoError(t, hb2.Append(common.HistorySample{Ts: tRoll, Stats: system.Stats{Cpu: 42}}))

	after := hb2.ReadSince(0, 10)
	require.Len(t, after.Samples, 1)
	assert.Equal(t, tRoll, after.Samples[0].Ts)
	assert.Equal(t, 42.0, after.Samples[0].Stats.Cpu)

	// Verify strict permissions on shard directory.
	info, err := os.Stat(filepath.Join(dir, historyDirName))
	require.NoError(t, err)
	assert.True(t, info.IsDir())
}

func TestHistoryBufferSkipsCorruptedTailFrame(t *testing.T) {
	dir := t.TempDir()
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	hb, err := newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }

	ts := now.Add(-10 * time.Minute).Unix()
	require.NoError(t, hb.Append(common.HistorySample{Ts: ts, Stats: system.Stats{Cpu: 55}}))

	slot := int((ts / 3600) % historyShardCount)
	f, err := os.OpenFile(hb.shardPath(slot), os.O_APPEND|os.O_WRONLY, 0o600)
	require.NoError(t, err)
	_, err = f.Write([]byte{0x00, 0x00, 0x00, 0x10, 0xff, 0xff})
	require.NoError(t, err)
	require.NoError(t, f.Close())

	resp := hb.ReadSince(0, 10)
	require.Len(t, resp.Samples, 1)
	assert.Equal(t, 55.0, resp.Samples[0].Stats.Cpu)
}

func TestHistoryWindowAndClockChanges(t *testing.T) {
	now := time.Date(2026, 12, 24, 15, 30, 0, 0, time.UTC)
	dir := t.TempDir()
	hb, err := newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }
	cutoff := now.Unix() - 86400
	for _, ts := range []int64{cutoff - 1, cutoff, cutoff + 90, now.Unix() - 30, cutoff + 120, now.Unix() - 45, now.Unix() + 1} {
		require.NoError(t, hb.Append(common.HistorySample{Ts: ts}))
	}
	require.Error(t, hb.Append(common.HistorySample{}))
	check := func(want ...int64) {
		t.Helper()
		got := hb.ReadSince(-1, 0)
		var times []int64
		for _, s := range got.Samples {
			times = append(times, s.Ts)
		}
		require.Equal(t, want, times)
	}
	check(cutoff, cutoff+90, now.Unix()-30)
	hb, err = newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }
	check(cutoff, cutoff+90, now.Unix()-30)
	now = now.Add(-2 * time.Minute)
	require.NoError(t, hb.Append(common.HistorySample{Ts: now.Unix()}))
	check(cutoff, cutoff+90, now.Unix())
	require.Equal(t, now.Unix(), hb.LastRecordedUnix())
	if runtime.GOOS != "windows" {
		for path, mode := range map[string]os.FileMode{hb.dir: 0700, hb.shardPath(now.Hour()): 0600} {
			fi, err := os.Stat(path)
			require.NoError(t, err)
			require.Equal(t, mode, fi.Mode().Perm())
		}
	}
}

func TestHistoryPaginationConcurrent(t *testing.T) {
	hb, err := newHistoryBuffer(t.TempDir())
	require.NoError(t, err)
	now := time.Now().Truncate(time.Hour).Add(45 * time.Minute)
	hb.nowFn = func() time.Time { return now }
	start := now.Unix() - 500
	var wg sync.WaitGroup
	wg.Go(func() {
		for range 8 {
			hb.ReadSince(-1, 1)
			hb.LastRecordedUnix()
		}
	})
	for i := range int64(500) {
		require.NoError(t, hb.Append(common.HistorySample{Ts: start + i}))
	}
	wg.Wait()
	for _, tc := range []struct{ limit, n int }{{0, 240}, {-1, 240}, {481, 480}, {65535, 480}, {1, 1}} {
		page := hb.ReadSince(-1, tc.limit)
		require.Len(t, page.Samples, tc.n)
		require.True(t, page.HasMore)
		require.Equal(t, start+int64(tc.n)-1, page.NextSinceUnixSec)
	}
	page := hb.ReadSince(start+19, 480)
	require.Len(t, page.Samples, 480)
	require.False(t, page.HasMore)
	require.Equal(t, start+499, page.NextSinceUnixSec)
	require.Equal(t, common.HistoryResponse{}, hb.ReadSince(page.NextSinceUnixSec, 0))
}

func TestHistoryShardRecovery(t *testing.T) {
	for name, tail := range map[string][]byte{"partial header": {0, 0}, "partial body": {0, 0, 0, 8, 1}, "oversize": {255, 255, 255, 255}, "zero": {0, 0, 0, 0}} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			hb, err := newHistoryBuffer(dir)
			require.NoError(t, err)
			ts := time.Now().UTC().Truncate(time.Hour).Add(-time.Minute).Unix()
			path := hb.shardPath(int(ts / 3600 % 24))
			require.NoError(t, os.WriteFile(hb.shardPath(int((ts/3600+1)%24)), nil, 0600))
			for i := range int64(2) {
				require.NoError(t, hb.Append(common.HistorySample{Ts: ts + i}))
				f, err := os.OpenFile(path, os.O_APPEND|os.O_WRONLY, 0600)
				require.NoError(t, err)
				if i == 0 {
					_, err = f.Write([]byte{0, 0, 0, 1, 255})
				} else {
					_, err = f.Write(tail)
				}
				require.NoError(t, err)
				require.NoError(t, f.Close())
			}
			hb, err = newHistoryBuffer(dir)
			require.NoError(t, err)
			require.NoError(t, hb.Append(common.HistorySample{Ts: ts + 2}))
			require.Len(t, hb.ReadSince(0, 0).Samples, 3)
			require.NoError(t, os.Truncate(path, maxHistoryShardBytes))
			require.NoError(t, hb.Append(common.HistorySample{Ts: ts + 3}))
			fi, err := os.Stat(path)
			require.NoError(t, err)
			require.LessOrEqual(t, fi.Size(), int64(maxHistoryShardBytes))
			require.Equal(t, ts+2, hb.LastRecordedUnix())
		})
	}
}

func TestHistoryHandlerWireFormat(t *testing.T) {
	hb, err := newHistoryBuffer(t.TempDir())
	require.NoError(t, err)
	a := &Agent{history: hb, handlerRegistry: NewHandlerRegistry()}
	ts := time.Now().Unix() - 60
	require.NoError(t, hb.Append(common.HistorySample{Ts: ts}))
	for _, raw := range [][]byte{nil, {0xa0}, {0xa1, 0, 0x20}, {0xa1, 0, 0}} {
		req := &common.HubRequest[cbor.RawMessage]{Action: common.GetHistory, Data: raw}
		var wire bytes.Buffer
		require.NoError(t, a.handleSSHRequest(&wire, req))
		var resp common.AgentResponse
		require.NoError(t, cbor.Unmarshal(wire.Bytes(), &resp))
		var page common.HistoryResponse
		require.NoError(t, transport.UnmarshalResponse(resp, common.GetHistory, &page))
		require.Equal(t, ts, page.NextSinceUnixSec)
		id := uint32(42)
		var ws common.AgentResponse
		ctx := &HandlerContext{Agent: a, Request: req, RequestID: &id, SendResponse: func(v any, i *uint32) error { ws = newAgentResponse(v, i); return nil }}
		require.Error(t, a.handlerRegistry.Handle(ctx))
		ctx.HubVerified = true
		require.NoError(t, a.handlerRegistry.Handle(ctx))
		require.Equal(t, &id, ws.Id)
		require.Equal(t, resp.Data, ws.Data)
		req.Data = []byte{0xff}
		require.Error(t, a.handlerRegistry.Handle(ctx))
	}
	require.Empty(t, (&Agent{}).readHistory(common.HistoryRequest{}))
}

func TestHistoryIntervalAndShutdown(t *testing.T) {
	for raw, want := range map[string]time.Duration{"": time.Minute, "0": 0, " false ": 0, "OFF": 0, "disabled": 0, "0s": 0, "bad": time.Minute, "-1m": time.Minute, "1ns": time.Second, "3s": 3 * time.Second, "100000h": 100000 * time.Hour, "999999999999h": time.Minute} {
		t.Setenv("BESZEL_AGENT_HISTORY_INTERVAL", raw)
		require.Equal(t, want, resolveHistoryInterval(), raw)
	}
	hb, err := newHistoryBuffer(t.TempDir())
	require.NoError(t, err)
	a := &Agent{history: hb}
	t.Setenv("BESZEL_AGENT_HISTORY_INTERVAL", "1h")
	ctx, cancel := context.WithCancel(t.Context())
	done := a.startHistoryLoop(ctx)
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("history sampler did not exit")
	}
}

// Exercise the shared slot at both ends of the retention window after a restart.
func TestHistoryBufferFullDayPagingAfterRestart(t *testing.T) {
	dir := t.TempDir()
	now := time.Date(2026, 12, 31, 23, 30, 0, 0, time.UTC)
	hb, err := newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }
	for minute := 0; minute <= 25*60; minute++ {
		require.NoError(t, hb.Append(common.HistorySample{Ts: now.Unix()}))
		if minute < 25*60 {
			now = now.Add(time.Minute)
		}
	}

	hb, err = newHistoryBuffer(dir)
	require.NoError(t, err)
	hb.nowFn = func() time.Time { return now }
	require.Equal(t, now.Unix(), hb.LastRecordedUnix())
	for _, tc := range []struct {
		limit, size int
	}{{-1, defaultHistoryLimit}, {97, 97}, {maxHistoryLimit + 1, maxHistoryLimit}} {
		want := now.Add(-24 * time.Hour).Unix()
		cursor := int64(0)
		for want <= now.Unix() {
			page := hb.ReadSince(cursor, tc.limit)
			remaining := int((now.Unix()-want)/60) + 1
			require.Len(t, page.Samples, min(tc.size, remaining))
			for _, sample := range page.Samples {
				require.Equal(t, want, sample.Ts)
				want += 60
			}
			require.Equal(t, want-60, page.NextSinceUnixSec)
			require.Equal(t, remaining > tc.size, page.HasMore)
			cursor = page.NextSinceUnixSec
		}
		require.Empty(t, hb.ReadSince(cursor, tc.limit))
	}
}
