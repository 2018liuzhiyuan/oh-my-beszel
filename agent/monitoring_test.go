//go:build testing

package agent

import (
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"testing"
	"time"

	"github.com/fxamacker/cbor/v2"
	"github.com/henrygd/beszel/internal/common"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/shirou/gopsutil/v4/disk"
	"github.com/stretchr/testify/require"
)

func TestMonitoringGPUInterval(t *testing.T) {
	for raw, seconds := range map[string]int{"": 15, "0s": 15, "-2m": 15, "broken": 15, "1ms": 5, "5s": 5, "5.1s": 6, "20s": 20, "1h": 60} {
		t.Setenv("BESZEL_AGENT_GPU_INTERVAL", raw)
		d := gpuInterval()
		require.Equal(t, time.Duration(seconds)*time.Second, d, raw)
		gm := GPUManager{pollInterval: d}
		require.Equal(t, strconv.Itoa(seconds*1000), gm.intervalMS())
	}
}

const psiSample = "some avg10=7.50 avg60=3.00 avg300=2.25 total=42\nfull avg60=1.25 avg300=0.50 avg10=1.75 total=39\n"

func TestMonitoringLinuxPressure(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux PSI")
	}
	if _, err := os.Stat("/proc/pressure/io"); err != nil {
		t.Skip("no I/O pressure data")
	}
	t.Setenv("HOST_PROC", "/proc")
	var c ioPressureCache
	got := c.read(time.Now())
	require.NotNil(t, got)
	for _, v := range got {
		require.GreaterOrEqual(t, v, 0.0)
		require.LessOrEqual(t, v, 100.0)
	}
	t.Logf("Linux I/O PSI %v", *got)
}

func TestMonitoringPressure(t *testing.T) {
	require.Equal(t, &[6]float64{7.5, 3, 2.25, 1.75, 1.25, 0.5}, parseIOPressure(psiSample))
	for _, raw := range []string{"", "some avg10=7", psiSample + "full avg60=0", "some avg10=NaN avg60=2 avg300=3\nfull avg10=0 avg60=0 avg300=0", "some avg10=101 avg60=2 avg300=3\nfull avg10=0 avg60=0 avg300=0"} {
		require.Nil(t, parseIOPressure(raw))
	}
	proc := t.TempDir()
	t.Setenv("HOST_PROC", proc)
	path := filepath.Join(proc, "pressure", "io")
	require.NoError(t, os.Mkdir(filepath.Dir(path), 0700))
	var cache ioPressureCache
	now := time.Now()
	require.Nil(t, cache.read(now))
	require.NoError(t, os.WriteFile(path, []byte(psiSample), 0600))
	require.Nil(t, cache.read(now.Add(59*time.Second)))
	first := cache.read(now.Add(time.Minute))
	require.NotNil(t, first)
	require.NoError(t, os.WriteFile(path, []byte("some avg10=0 avg60=0 avg300=0\nfull avg10=0 avg60=0 avg300=0"), 0600))
	require.Same(t, first, cache.read(now.Add(69*time.Second)))
	require.Equal(t, &[6]float64{}, cache.read(now.Add(70*time.Second)))
	require.Equal(t, 7.5, first[0])
}

func TestMonitoringIOPS(t *testing.T) {
	prev := prevDisk{readCount: 2, writeCount: 4, readBytes: 90, ioTime: 5}
	next := disk.IOCountersStat{ReadCount: 5, WriteCount: 12, ReadBytes: 100, IoTime: 6}
	require.False(t, diskCountersReset(next, prev))
	require.Equal(t, &[2]float64{1.5, 4}, diskIOPS(next, prev, 2*time.Second))
	next.ReadCount = 2
	require.Equal(t, &[2]float64{0, 8}, diskIOPS(next, prev, time.Second))
	next.ReadCount = 1
	require.True(t, diskCountersReset(next, prev))
	next.ReadCount = 2
	next.IoTime = 0
	require.True(t, diskCountersReset(next, prev))
}

func TestMonitoringStorage(t *testing.T) {
	stats := system.Stats{IOPressure: parseIOPressure(psiSample), IOPS: &[2]float64{0, 8}, DiskReadPs: 1, DiskWritePs: 2, NetworkSent: 3, NetworkRecv: 4, DiskIO: [2]uint64{1048576, 2097152}, Bandwidth: [2]uint64{3145728, 4194304}}
	hb, err := newHistoryBuffer(t.TempDir())
	require.NoError(t, err)
	now := time.Now().Unix()
	require.NoError(t, hb.Append(common.HistorySample{Ts: now, Stats: stats}))
	samples := hb.ReadSince(now-1, 20).Samples
	require.Len(t, samples, 1)
	got := samples[0].Stats
	require.Equal(t, stats.IOPressure, got.IOPressure)
	require.Equal(t, stats.IOPS, got.IOPS)
	require.Equal(t, stats.DiskIO, got.DiskIO)
	require.Equal(t, stats.Bandwidth, got.Bandwidth)
	require.Zero(t, got.DiskReadPs)
	require.Zero(t, got.NetworkSent)
	before, err := cbor.Marshal(stats)
	require.NoError(t, err)
	after, err := cbor.Marshal(got)
	require.NoError(t, err)
	require.Less(t, len(after), len(before))
	legacy := system.Stats{DiskReadPs: 1, NetworkSent: 2}
	legacy.CompactRates()
	require.Equal(t, 1.0, legacy.DiskReadPs)
	require.Equal(t, 2.0, legacy.NetworkSent)
	raw, err := json.Marshal(legacy)
	require.NoError(t, err)
	require.NotContains(t, string(raw), "psi")
	require.NotContains(t, string(raw), "iops")
	t.Logf("CBOR bytes %d -> %d", len(before), len(after))
}

func TestMonitoringSensorSnapshot(t *testing.T) {
	now := time.Now()
	a := Agent{sensorConfig: &SensorConfig{skipCollection: true}, sensors: sensorSnapshot{
		next: now.Add(10 * time.Second), temps: map[string]float64{"cpu": 52}, fans: map[string]uint16{"cpu": 900}, dashboardTemp: 52,
	}}
	var s system.Stats
	for i := 0; i < 100; i++ {
		a.updateSensors(&s, now.Add(time.Duration(i)*time.Millisecond))
		require.Len(t, s.Temperatures, 1)
		require.Equal(t, uint16(900), s.Fans["cpu"])
		require.Equal(t, 52.0, a.systemInfo.DashboardTemp)
		s.Temperatures["gpu"] = 75
		s.Fans["cpu"] = 0
		a.systemInfo.DashboardTemp = 75
	}
	a.updateSensors(&s, now.Add(10*time.Second))
	require.Empty(t, s.Temperatures)
	require.Zero(t, a.systemInfo.DashboardTemp)
}
