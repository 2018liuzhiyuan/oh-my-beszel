package systems

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/henrygd/beszel/internal/common"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/hub/transport"
	"github.com/henrygd/beszel/internal/records"
	"github.com/pocketbase/dbx"
	"github.com/pocketbase/pocketbase/core"
	"github.com/pocketbase/pocketbase/tools/types"
)

const (
	historyBackfillWindow   = 24 * time.Hour
	historyBackfillGap      = 2 * time.Minute
	historyBackfillPageSize = 240
	historyBackfillMaxPages = int(historyBackfillWindow/time.Second) / historyBackfillPageSize
)

// latestSystemStatUnix returns the Unix second timestamp of the newest
// system_stats record for this system, or 0 if none exist yet.
func (sys *System) latestSystemStatUnix(app core.App) int64 {
	var row struct {
		Created types.DateTime `db:"created"`
	}
	err := app.DB().NewQuery(
		"SELECT created FROM system_stats WHERE system = {:system} AND type = '1m' ORDER BY created DESC LIMIT 1",
	).Bind(dbx.Params{"system": sys.Id}).One(&row)
	if err != nil || row.Created.IsZero() {
		return 0
	}
	return row.Created.Time().UTC().Unix()
}

func historyStart(prev int64, now time.Time) (int64, bool) {
	if prev > now.Unix() {
		prev = 0
	}
	return max(prev, now.Add(-historyBackfillWindow).Unix()-1), prev == 0 || prev <= now.Add(-historyBackfillGap).Unix()
}

func (sys *System) beginHistoryCheck() (int64, bool) {
	if sys.historyBackfilling.Load() || !sys.historyBackfillNeeded.Swap(false) {
		return 0, false
	}
	if since := sys.historySince.Load(); since != 0 {
		return since, true
	}
	return sys.latestSystemStatUnix(sys.manager.hub), true
}

func (sys *System) maybeBackfillHistory(prev int64) {
	since, needed := historyStart(prev, time.Now())
	if !needed {
		return
	}
	if !sys.historyBackfilling.CompareAndSwap(false, true) {
		sys.historyBackfillNeeded.Store(true)
		return
	}

	// Borrow the live connection without mutating the updater's transport or version.
	var request historyRequest
	if ws := sys.WsConn; ws != nil && ws.IsConnected() {
		request = transport.NewWebSocketTransport(ws).Request
	} else if client := sys.client.Load(); client != nil {
		ssh := transport.NewSSHTransport(transport.SSHTransportConfig{})
		ssh.SetClient(client)
		request = func(ctx context.Context, action common.WebSocketAction, req, dest any) error {
			// SSHTransport only times out session creation. Interrupt a stalled read too.
			stop := context.AfterFunc(ctx, func() { client.Close() })
			defer stop()
			return ssh.Request(ctx, action, req, dest)
		}
	}
	if request == nil {
		sys.historySince.Store(since)
		sys.historyBackfillNeeded.Store(true)
		sys.historyBackfilling.Store(false)
		return
	}
	sys.startBackfill(since, request)
}

func (sys *System) startBackfill(since int64, request historyRequest) {
	sys.historySince.Store(since)
	ctx := sys.ctx
	sys.historyWG.Go(func() {
		defer sys.historyBackfilling.Store(false)
		err := sys.backfillHistory(ctx, since, request)
		if err != nil {
			sys.historyBackfillNeeded.Store(true)
			if ctx.Err() == nil {
				sys.manager.hub.Logger().Debug("History backfill deferred", "system", sys.Id, "err", err)
			}
			return
		}
		sys.historySince.Store(0)
	})
}

type historyRequest func(context.Context, common.WebSocketAction, any, any) error

func (sys *System) backfillHistory(ctx context.Context, since int64, request historyRequest) error {
	now := time.Now().UTC()
	samples, err := fetchHistory(ctx, since, now, request)
	if err != nil || len(samples) == 0 {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	inserted, err := saveBackfilledHistory(sys.manager.hub, sys.Id, samples, now)
	if err == nil && inserted > 0 {
		sys.manager.hub.Logger().Info("Backfilled offline history", "system", sys.Id, "records", inserted, "samples", len(samples))
	}
	return err
}

func fetchHistory(ctx context.Context, since int64, now time.Time, request historyRequest) ([]common.HistorySample, error) {
	since = max(since, now.Add(-historyBackfillWindow).Unix()-1)
	until := now.Add(-time.Minute).Unix()
	var collected []common.HistorySample
	for range historyBackfillMaxPages {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if since >= until {
			return collected, nil
		}
		pageCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
		var resp common.HistoryResponse
		err := request(pageCtx, common.GetHistory, common.HistoryRequest{SinceUnixSec: since, Limit: historyBackfillPageSize}, &resp)
		cancel()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if err != nil {
			msg := strings.ToLower(err.Error())
			if strings.Contains(msg, "unknown action") || strings.Contains(msg, "unsupported action") {
				return nil, nil
			}
			return nil, err
		}
		if len(resp.Samples) > historyBackfillPageSize {
			return nil, errors.New("history page exceeds requested limit")
		}
		latest := since
		for _, sample := range resp.Samples {
			latest = max(latest, sample.Ts)
			if sample.Ts > since && sample.Ts <= until {
				collected = append(collected, sample)
			}
		}
		if !resp.HasMore {
			return collected, nil
		}
		// Validate before stopping at the live boundary. A cursor beyond the
		// returned samples would silently skip the rest of the offline window.
		if latest <= since || resp.NextSinceUnixSec != latest {
			return nil, errors.New("history cursor does not match page progress")
		}
		if latest >= until {
			return collected, nil
		}
		since = latest
	}
	return nil, errors.New("history page limit exceeded")
}

type historyBucketSpec struct {
	recordType string
	bucketDur  time.Duration
	maxAge     time.Duration
}

// saveBackfilledHistory persists recent 1m samples (<= 1h) and pre-aggregates
// 10m/20m/120m/480m buckets for the full 24h catch-up window so charts remain
// complete after routine 1m pruning without storing redundant 1m rows.
func saveBackfilledHistory(app core.App, systemId string, samples []common.HistorySample, now time.Time) (int, error) {
	if len(samples) == 0 {
		return 0, nil
	}
	nowUTC := now.UTC()
	seen := make(map[int64]bool, len(samples))
	unique := make([]common.HistorySample, 0, len(samples))
	for _, sample := range samples {
		if sample.Ts <= 0 || sample.Ts > nowUTC.Unix() || seen[sample.Ts] {
			continue
		}
		sample.Stats.CompactRates()
		seen[sample.Ts] = true
		unique = append(unique, sample)
	}
	samples = unique
	maxAge := time.Duration(records.ResolveRetentionDays(app)) * 24 * time.Hour

	buckets := []historyBucketSpec{
		{recordType: "10m", bucketDur: 10 * time.Minute, maxAge: min(12*time.Hour, maxAge)},
		{recordType: "20m", bucketDur: 20 * time.Minute, maxAge: min(24*time.Hour, maxAge)},
		{recordType: "120m", bucketDur: 120 * time.Minute, maxAge: min(7*24*time.Hour, maxAge)},
		{recordType: "480m", bucketDur: 480 * time.Minute, maxAge: maxAge},
	}

	oneMinRetention := min(time.Hour, maxAge)
	oneMinCutoff := nowUTC.Add(-oneMinRetention).Unix()

	inserted := 0
	err := app.RunInTransaction(func(txApp core.App) error {
		collection, err := txApp.FindCachedCollectionByNameOrId("system_stats")
		if err != nil {
			return err
		}

		// Load existing timestamps within the last 24h + padding to keep inserts idempotent.
		queryCutoff := nowUTC.Add(-historyBackfillWindow - 8*time.Hour)
		for _, s := range samples {
			if ts := time.Unix(s.Ts, 0).UTC().Truncate(8 * time.Hour); ts.Before(queryCutoff) {
				queryCutoff = ts
			}
		}
		var existingRows []struct {
			Type    string         `db:"type"`
			Created types.DateTime `db:"created"`
		}
		if err := txApp.DB().NewQuery(
			"SELECT type, created FROM system_stats WHERE system = {:system} AND created >= {:cutoff}",
		).Bind(dbx.Params{"system": systemId, "cutoff": queryCutoff.Format(types.DefaultDateLayout)}).All(&existingRows); err != nil {
			return err
		}

		existing1m := make(map[int64]struct{})
		existingBuckets := make(map[string]map[int64]struct{})
		for _, spec := range buckets {
			existingBuckets[spec.recordType] = make(map[int64]struct{})
		}
		for _, row := range existingRows {
			ts := row.Created.Time().UTC().Unix()
			if row.Type == "1m" {
				// Bucket by minute to match incoming samples and avoid near-duplicate rows.
				existing1m[ts/60] = struct{}{}
				continue
			}
			for _, spec := range buckets {
				if row.Type == spec.recordType {
					existingBuckets[spec.recordType][ts/int64(spec.bucketDur.Seconds())] = struct{}{}
					break
				}
			}
		}

		// Insert raw 1m records that are still inside the 1m retention window.
		for _, sample := range samples {
			if sample.Ts < oneMinCutoff {
				continue
			}
			minBucket := sample.Ts / 60
			if _, exists := existing1m[minBucket]; exists {
				continue
			}
			rec := core.NewRecord(collection)
			rec.Set("system", systemId)
			rec.Set("type", "1m")
			rec.Set("stats", sample.Stats)
			rec.SetRaw("created", time.Unix(sample.Ts, 0).UTC().Format(types.DefaultDateLayout))
			if err := txApp.SaveNoValidate(rec); err != nil {
				return err
			}
			existing1m[minBucket] = struct{}{}
			inserted++
		}

		// Pre-aggregate coarser buckets using the existing averaging helper.
		for _, spec := range buckets {
			bucketSec := int64(spec.bucketDur.Seconds())
			bucketCutoff := nowUTC.Add(-spec.maxAge).Unix()
			grouped := make(map[int64][]system.Stats)
			lastTsInBucket := make(map[int64]int64)
			for _, sample := range samples {
				if sample.Ts < bucketCutoff {
					continue
				}
				b := sample.Ts / bucketSec
				if _, exists := existingBuckets[spec.recordType][b]; exists {
					continue
				}
				grouped[b] = append(grouped[b], sample.Stats)
				if sample.Ts > lastTsInBucket[b] {
					lastTsInBucket[b] = sample.Ts
				}
			}
			for b, statsSlice := range grouped {
				if len(statsSlice) == 0 {
					continue
				}
				recordTs := lastTsInBucket[b]
				avg := records.AverageSystemStatsSlice(statsSlice)
				rec := core.NewRecord(collection)
				rec.Set("system", systemId)
				rec.Set("type", spec.recordType)
				rec.Set("stats", avg)
				rec.SetRaw("created", time.Unix(recordTs, 0).UTC().Format(types.DefaultDateLayout))
				if err := txApp.SaveNoValidate(rec); err != nil {
					return err
				}
				existingBuckets[spec.recordType][b] = struct{}{}
				inserted++
			}
		}

		return nil
	})
	if err != nil {
		return 0, err
	}
	return inserted, nil
}
