package agent

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"github.com/fxamacker/cbor/v2"
	"github.com/henrygd/beszel/internal/common"
)

const (
	historyDirName         = "history"
	historyShardCount      = 24
	historyRetention       = 24 * time.Hour
	defaultHistoryInterval = 60 * time.Second
	defaultHistoryLimit    = 240
	maxHistoryLimit        = 480
	maxHistoryFrameBytes   = 1 << 20 // 1 MiB safety cap per sample
	maxHistoryShardBytes   = 4 << 20 // 4 MiB safety cap per hourly shard
	historyHeaderSize      = 4
)

// historyBuffer persists up to 24 hours of system.Stats snapshots in 24
// UTC-hour shard files under $DATA_DIR/history/ with 0700/0600 permissions.
// Each record is framed as a 4-byte big-endian length followed by CBOR data.
type historyBuffer struct {
	mu  sync.Mutex
	dir string

	shardLastTs [historyShardCount]int64 // Highest sample timestamp stored in each slot

	nowFn func() time.Time
}

func newHistoryBuffer(dataDir string) (*historyBuffer, error) {
	if dataDir == "" {
		return nil, errors.New("data directory is empty")
	}
	dir := filepath.Join(dataDir, historyDirName)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("create history dir: %w", err)
	}
	// Tighten permissions even if the directory already existed.
	if err := os.Chmod(dir, 0700); err != nil {
		return nil, err
	}

	hb := &historyBuffer{
		dir:   dir,
		nowFn: func() time.Time { return time.Now().UTC() },
	}
	if err := hb.loadIndex(); err != nil {
		return nil, err
	}
	return hb, nil
}

func (hb *historyBuffer) shardPath(slot int) string {
	return filepath.Join(hb.dir, fmt.Sprintf("%02d.cbor", slot))
}

func (hb *historyBuffer) loadIndex() error {
	for slot := range historyShardCount {
		path := hb.shardPath(slot)
		end, err := scanShard(path, func(sample common.HistorySample, _ []byte) {
			if int(sample.Ts/3600%historyShardCount) == slot {
				hb.shardLastTs[slot] = max(hb.shardLastTs[slot], sample.Ts)
			}
		})
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return err
		}
		if err := os.Chmod(path, 0600); err != nil {
			return err
		}
		// Appending behind a torn header would hide every subsequent sample.
		if info, err := os.Stat(path); err != nil {
			return err
		} else if info.Size() != end {
			if err := os.Truncate(path, end); err != nil {
				return err
			}
		}
	}
	return nil
}

func (hb *historyBuffer) LastRecordedUnix() int64 {
	hb.mu.Lock()
	defer hb.mu.Unlock()
	now := hb.nowFn().Unix()
	var last int64
	for _, ts := range hb.shardLastTs {
		if ts <= now {
			last = max(last, ts)
		}
	}
	return last
}

func (hb *historyBuffer) Append(sample common.HistorySample) error {
	if sample.Ts <= 0 {
		return errors.New("sample timestamp must be positive")
	}
	sample.Stats.CompactRates()
	payload, err := cbor.Marshal(sample)
	if err != nil {
		return fmt.Errorf("marshal history sample: %w", err)
	}
	if len(payload) == 0 || len(payload) > maxHistoryFrameBytes {
		return fmt.Errorf("history frame size %d out of bounds", len(payload))
	}

	hb.mu.Lock()
	defer hb.mu.Unlock()

	now := hb.nowFn().UTC()
	cutoff := now.Add(-historyRetention).Unix()
	if sample.Ts < cutoff || sample.Ts > now.Unix() {
		return nil
	}

	hourBucket := sample.Ts / 3600
	slot := int(hourBucket % historyShardCount)
	path := hb.shardPath(slot)

	last := hb.shardLastTs[slot]
	if last <= now.Unix() && sample.Ts <= last {
		return nil
	}
	frame := binary.BigEndian.AppendUint32(nil, uint32(len(payload)))
	frame = append(frame, payload...)
	flags := os.O_CREATE | os.O_WRONLY | os.O_APPEND
	if last > now.Unix() || last/3600 != hourBucket {
		// The first and last partial hours of a sliding day share one slot.
		var keep []byte
		if last >= cutoff {
			_, err := scanShard(path, func(old common.HistorySample, raw []byte) {
				if old.Ts >= cutoff && old.Ts < sample.Ts && len(keep)+len(raw)+len(frame) <= maxHistoryShardBytes {
					keep = append(keep, raw...)
				}
			})
			if err != nil {
				return err
			}
		}
		frame = append(keep, frame...)
		flags = os.O_CREATE | os.O_WRONLY | os.O_TRUNC
	}
	f, err := os.OpenFile(path, flags, 0600)
	if err != nil {
		return fmt.Errorf("open history shard: %w", err)
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if info.Size()+int64(len(frame)) > maxHistoryShardBytes {
		return nil
	}
	if _, err := f.Write(frame); err != nil {
		_ = f.Truncate(info.Size())
		return fmt.Errorf("write history frame: %w", err)
	}
	hb.shardLastTs[slot] = sample.Ts
	return nil
}

// ReadSince returns buffered samples within the last 24 hours whose timestamp
// is strictly greater than sinceUnixSec, ordered ascending by timestamp.
func (hb *historyBuffer) ReadSince(sinceUnixSec int64, limit int) common.HistoryResponse {
	if limit <= 0 {
		limit = defaultHistoryLimit
	} else if limit > maxHistoryLimit {
		limit = maxHistoryLimit
	}

	hb.mu.Lock()
	defer hb.mu.Unlock()
	now := hb.nowFn().Unix()
	since := max(sinceUnixSec, now-int64(historyRetention/time.Second)-1)
	var resp common.HistoryResponse
	if since >= now {
		return resp
	}

	// Scan only as far as the first sample of the next page. At rollover
	// the same file may contain two partial hours from different dates.
	for hour := (since + 1) / 3600; hour <= now/3600; hour++ {
		slot := int(hour % historyShardCount)
		if slot < 0 || hb.shardLastTs[slot] <= since {
			continue
		}
		byTime := make(map[int64]common.HistorySample)
		_, _ = scanShard(hb.shardPath(slot), func(sample common.HistorySample, _ []byte) {
			if sample.Ts/3600 == hour && sample.Ts > since && sample.Ts <= now {
				byTime[sample.Ts] = sample
			}
		})
		for _, ts := range slices.Sorted(maps.Keys(byTime)) {
			if len(resp.Samples) == limit {
				resp.HasMore = true
				return resp
			}
			resp.Samples = append(resp.Samples, byTime[ts])
			resp.NextSinceUnixSec = ts
		}
	}
	return resp
}

// scanShard returns the byte offset after the last complete frame.
func scanShard(path string, visit func(common.HistorySample, []byte)) (int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxHistoryShardBytes))
	if err != nil {
		return 0, err
	}
	var end int
	for len(data) >= historyHeaderSize {
		n := binary.BigEndian.Uint32(data)
		if n == 0 || n > maxHistoryFrameBytes || int(n) > len(data)-historyHeaderSize {
			break
		}
		size := historyHeaderSize + int(n)
		var sample common.HistorySample
		if err := cbor.Unmarshal(data[historyHeaderSize:size], &sample); err == nil && sample.Ts > 0 {
			visit(sample, data[:size])
		}
		end += size
		data = data[size:]
	}
	return int64(end), nil
}
