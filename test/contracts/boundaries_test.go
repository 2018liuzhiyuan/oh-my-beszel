package contracts_test

import (
	"math"
	"testing"
	"time"

	"github.com/blang/semver"
	"github.com/henrygd/beszel/agent/deltatracker"
	"github.com/henrygd/beszel/internal/beszel"
	"github.com/henrygd/beszel/internal/entities/container"
	"github.com/henrygd/beszel/internal/entities/smart"
	"github.com/henrygd/beszel/internal/entities/systemd"
	"github.com/henrygd/beszel/internal/hub/expirymap"
	"github.com/stretchr/testify/require"
)

func TestVersionContract_is_semver_and_compatibility_versions_are_ordered(t *testing.T) {
	// Given
	version := beszel.Version

	// When
	parsed, err := semver.Parse(version)

	// Then
	require.NoError(t, err)
	require.True(t, parsed.GTE(beszel.MinVersionAgentResponse))
	require.True(t, beszel.MinVersionAgentResponse.GTE(beszel.MinVersionCbor))
}

func TestSmartRawValueParser_handles_numeric_boundaries(t *testing.T) {
	// Given
	tests := []struct {
		name  string
		input string
		value uint64
		ok    bool
	}{
		{name: "empty", input: "", ok: false},
		{name: "zero", input: "0", value: 0, ok: true},
		{name: "maximum", input: "18446744073709551615", value: math.MaxUint64, ok: true},
		{name: "overflow", input: "18446744073709551616", ok: false},
		{name: "annotated", input: "7344 (253d 8h)", value: 7344, ok: true},
		{name: "duration", input: "0h+0m+0.000s", value: 0, ok: true},
		{name: "unicode only", input: "无数据", ok: false},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			// When
			value, ok := smart.ParseSmartRawValueString(tt.input)

			// Then
			require.Equal(t, tt.ok, ok)
			require.Equal(t, tt.value, value)
		})
	}
}

func TestContainerCPUCalculations_reset_on_counter_rollback(t *testing.T) {
	// Given
	now := time.Unix(100, 0)
	stats := container.ApiStats{
		Read: now, NumProcs: 8,
		CPUStats: container.CPUStats{
			CPUUsage: container.CPUUsage{TotalUsage: 99}, SystemUsage: 999, OnlineCPUs: 8,
		},
	}

	// When
	linux := stats.CalculateCpuPercentLinux(100, 1000)
	podman := stats.CalculateCpuPercentPodman(100, now.Add(-time.Second))
	windows := stats.CalculateCpuPercentWindows(100, now.Add(-time.Second))

	// Then
	require.Zero(t, linux)
	require.Zero(t, podman)
	require.Zero(t, windows)
}

func TestDeltaTracker_handles_signed_extremes_without_shared_state(t *testing.T) {
	// Given
	tracker := deltatracker.NewDeltaTracker[string, int64]()
	tracker.Set("counter", math.MinInt64)
	tracker.Cycle()
	tracker.Set("counter", math.MinInt64+1)

	// When
	delta := tracker.Delta("counter")
	deltas := tracker.Deltas()
	deltas["counter"] = 99

	// Then
	require.EqualValues(t, 1, delta)
	require.EqualValues(t, 1, tracker.Delta("counter"))
}

func TestExpiryMap_treats_negative_ttl_as_expired(t *testing.T) {
	// Given
	values := expirymap.New[string](time.Hour)
	t.Cleanup(values.StopCleaner)
	values.Set("expired", "value", -time.Nanosecond)

	// When
	value, ok := values.GetOk("expired")

	// Then
	require.False(t, ok)
	require.Empty(t, value)
}

func TestSystemdParsers_map_unknown_states_to_safe_defaults(t *testing.T) {
	// Given
	unknown := "future-state"

	// When
	state := systemd.ParseServiceStatus(unknown)
	subState := systemd.ParseServiceSubState(unknown)

	// Then
	require.Equal(t, systemd.StatusInactive, state)
	require.Equal(t, systemd.SubStateUnknown, subState)
}

func FuzzSmartRawValueParser_never_panics(f *testing.F) {
	f.Add("")
	f.Add("7344 (253d 8h)")
	f.Add("0h+0m+0.000s")
	f.Add(string([]byte{0, 0xff, 0x7f}))
	f.Fuzz(func(t *testing.T, input string) {
		_, _ = smart.ParseSmartRawValueString(input)
	})
}
