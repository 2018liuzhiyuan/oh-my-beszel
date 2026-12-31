package contracts_test

import (
	"encoding/json"
	"math"
	"testing"

	"github.com/fxamacker/cbor/v2"
	"github.com/henrygd/beszel/internal/entities/container"
	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/entities/systemd"
	"github.com/stretchr/testify/require"
)

func TestSystemTransport_roundtrips_boundary_values(t *testing.T) {
	// Given
	gpuPercent := 0.0
	maxTemperature := int16(-40)
	original := system.CombinedData{
		Stats: system.Stats{
			Cpu: 100, Mem: math.MaxFloat32, Bandwidth: [2]uint64{0, math.MaxUint64},
			CpuCoresUsage: system.Uint8Slice{0, 1, 254, 255},
			Temperatures:  map[string]float64{"cold": -273.15, "hot": 1e6},
			Fans:          map[string]uint16{"stopped": 0, "max": math.MaxUint16},
			Batteries:     map[string]uint8{"empty": 0, "full": 100},
			GPUData: map[string]system.GPUData{
				"gpu-0": {Name: "GPU | unicode 显卡", Usage: 0, MemoryTotal: math.MaxFloat32},
			},
		},
		Info: system.Info{
			AgentVersion: "0.18.8", GpuPct: &gpuPercent, MaxTemp: &maxTemperature,
			ExtraFsPct: map[string]float64{"root": 0, "full": 100},
		},
		Containers: []*container.Stats{{
			Name: "boundary", Cpu: 100, Bandwidth: [2]uint64{math.MaxUint64, 0},
		}},
		SystemdServices: []*systemd.Service{{Name: "test.service", State: systemd.StatusFailed}},
		Details:         &system.Details{Hostname: "边界主机", Arch: "amd64", MemoryTotal: math.MaxUint64},
	}

	tests := []struct {
		name   string
		encode func(system.CombinedData) ([]byte, error)
		decode func([]byte, *system.CombinedData) error
	}{
		{
			name:   "json",
			encode: func(value system.CombinedData) ([]byte, error) { return json.Marshal(value) },
			decode: func(data []byte, value *system.CombinedData) error { return json.Unmarshal(data, value) },
		},
		{
			name:   "cbor",
			encode: func(value system.CombinedData) ([]byte, error) { return cbor.Marshal(value) },
			decode: func(data []byte, value *system.CombinedData) error { return cbor.Unmarshal(data, value) },
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			// When
			encoded, err := tt.encode(original)
			require.NoError(t, err)
			var decoded system.CombinedData
			require.NoError(t, tt.decode(encoded, &decoded))

			// Then
			require.Equal(t, original, decoded)
		})
	}
}

func TestSystemTransport_rejects_non_finite_numbers(t *testing.T) {
	// Given
	value := system.Stats{Cpu: math.Inf(1)}

	// When
	_, err := json.Marshal(value)

	// Then
	require.Error(t, err)
}

func FuzzSystemStatsJSONRoundTrip(f *testing.F) {
	f.Add(0.0, 0.0, uint64(0), uint8(0))
	f.Add(100.0, -273.15, uint64(math.MaxUint64), uint8(255))
	f.Fuzz(func(t *testing.T, cpu float64, temperature float64, bandwidth uint64, core uint8) {
		if math.IsNaN(cpu) || math.IsInf(cpu, 0) || math.IsNaN(temperature) || math.IsInf(temperature, 0) {
			return
		}
		original := system.Stats{
			Cpu: cpu, Temperatures: map[string]float64{"sensor": temperature},
			Bandwidth: [2]uint64{bandwidth, bandwidth}, CpuCoresUsage: system.Uint8Slice{core},
		}
		encoded, err := json.Marshal(original)
		require.NoError(t, err)
		var decoded system.Stats
		require.NoError(t, json.Unmarshal(encoded, &decoded))
		require.Equal(t, original, decoded)
	})
}
