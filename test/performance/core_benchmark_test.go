package performance_test

import (
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/henrygd/beszel/agent/deltatracker"
	"github.com/henrygd/beszel/internal/entities/container"
	"github.com/henrygd/beszel/internal/entities/smart"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/hub/expirymap"
	"github.com/henrygd/beszel/internal/records"
)

var (
	bytesSink   []byte
	statsSink   system.Stats
	uintSink    uint64
	floatSink   float64
	booleanSink bool
)

func BenchmarkSmartRawValueParse(b *testing.B) {
	for b.Loop() {
		uintSink, booleanSink = smart.ParseSmartRawValueString("7344 (253d 8h)")
	}
}

func BenchmarkSystemJSONRoundTrip(b *testing.B) {
	fixture := system.CombinedData{
		Stats: system.Stats{
			Cpu: 72.5, Mem: 32768, MemPct: 64.1,
			Temperatures:  map[string]float64{"cpu": 61.2, "gpu": 58.4},
			Fans:          map[string]uint16{"cpu": 1800},
			GPUData:       map[string]system.GPUData{"0": {Name: "GPU", Usage: 88, MemoryUsed: 12, MemoryTotal: 24}},
			CpuCoresUsage: system.Uint8Slice{10, 20, 30, 40, 50, 60, 70, 80},
		},
		Info: system.Info{AgentVersion: "0.18.8", Threads: 16, Uptime: 123456},
		Containers: []*container.Stats{
			{Name: "api", Cpu: 31.2, Mem: 512},
			{Name: "database", Cpu: 12.4, Mem: 2048},
		},
	}
	b.ReportAllocs()
	for b.Loop() {
		encoded, err := json.Marshal(fixture)
		if err != nil {
			b.Fatal(err)
		}
		var decoded system.CombinedData
		if err := json.Unmarshal(encoded, &decoded); err != nil {
			b.Fatal(err)
		}
		bytesSink = encoded
	}
}

func BenchmarkRecordsAverageHundredSamples(b *testing.B) {
	fixture := make([]system.Stats, 100)
	for index := range fixture {
		fixture[index] = system.Stats{
			Cpu: float64(index), MemPct: float64(index) / 2,
			Temperatures: map[string]float64{"cpu": 40 + float64(index)/10},
			GPUData:      map[string]system.GPUData{"0": {Name: "GPU", Usage: float64(index)}},
			ExtraFs:      map[string]*system.FsStats{"archive": {DiskTotal: 1024, DiskUsed: float64(index)}},
		}
	}
	b.ReportAllocs()
	for b.Loop() {
		statsSink = records.AverageSystemStatsSlice(fixture)
	}
}

func BenchmarkDeltaTrackerCycle(b *testing.B) {
	tracker := deltatracker.NewDeltaTracker[string, uint64]()
	tracker.Set("counter", 1)
	tracker.Cycle()
	b.ReportAllocs()
	for index := 0; b.Loop(); index++ {
		tracker.Set("counter", uint64(index+2))
		uintSink = tracker.Delta("counter")
		tracker.Cycle()
	}
}

func BenchmarkExpiryMapLookup(b *testing.B) {
	values := expirymap.New[string](time.Hour)
	b.Cleanup(values.StopCleaner)
	values.Set("key", "value", time.Hour)
	b.ReportAllocs()
	for b.Loop() {
		_, booleanSink = values.GetOk("key")
	}
}

func BenchmarkContainerCPUCalculation(b *testing.B) {
	previous := time.Unix(100, 0)
	stats := container.ApiStats{
		Read: previous.Add(time.Second),
		CPUStats: container.CPUStats{
			CPUUsage: container.CPUUsage{TotalUsage: 900_000_000}, OnlineCPUs: 8,
		},
	}
	b.ReportAllocs()
	for b.Loop() {
		floatSink = stats.CalculateCpuPercentPodman(100_000_000, previous)
	}
}

func TestPerformanceFixtures_have_observable_outputs(t *testing.T) {
	// Given
	tracker := deltatracker.NewDeltaTracker[string, int]()
	tracker.Set("value", 1)
	tracker.Cycle()
	tracker.Set("value", 2)

	// When
	value := tracker.Delta("value")

	// Then
	if value != 1 {
		t.Fatalf("unexpected performance fixture delta: %s", fmt.Sprint(value))
	}
}
