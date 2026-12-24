//go:build testing

package alerts_test

import (
	"testing"

	"github.com/henrygd/beszel/internal/alerts"
	"github.com/henrygd/beszel/internal/entities/system"
	beszelTests "github.com/henrygd/beszel/internal/tests"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestGpuFreeAlertReleasesAfterRestartAndAtZeroFree(t *testing.T) {
	hub, user := beszelTests.GetHubWithUser(t)
	defer hub.Cleanup()

	systems, err := beszelTests.CreateSystems(hub, 1, user.Id, "up")
	require.NoError(t, err)
	sys := systems[0]

	alert, err := beszelTests.CreateRecord(hub, "alerts", map[string]any{
		"name":      "GpuMemoryFree",
		"system":    sys.Id,
		"user":      user.Id,
		"value":     16,
		"min":       1,
		"triggered": true,
	})
	require.NoError(t, err)

	// Fresh AlertManager simulates a hub restart where in-memory gpuFree state is empty
	// while the alert record in DB is still marked triggered.
	am := alerts.NewTestAlertManagerWithoutWorker(hub)
	defer am.Stop()

	am.SampleGpuFreeAlerts(sys.Id, &system.CombinedData{
		Stats: system.Stats{
			GPUData: map[string]system.GPUData{
				"0": {
					MemoryTotal: 24 * 1024,
					MemoryUsed:  24 * 1024, // 0 GB free
				},
			},
		},
	})

	refreshed, err := hub.FindRecordById("alerts", alert.Id)
	require.NoError(t, err)
	assert.False(t, refreshed.GetBool("triggered"), "GpuMemoryFree alert should be cleared when free VRAM drops to 0 GB")
}
