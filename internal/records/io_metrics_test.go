//go:build testing

package records_test

import (
	"fmt"
	"testing"

	"github.com/henrygd/beszel/internal/tests"

	"github.com/henrygd/beszel/internal/entities/system"
	"github.com/henrygd/beszel/internal/records"
	"github.com/stretchr/testify/require"
)

func TestMonitoringRollups(t *testing.T) {
	require.Nil(t, records.AverageSystemStatsSlice([]system.Stats{{}}).IOPressure)
	samples := []system.Stats{
		{},
		{IOPressure: &[6]float64{4, 5, 7, 1, 2, 3}, MaxIOPressure: &[6]float64{8, 7, 6, 5, 4, 3}, IOPS: &[2]float64{2, 6}, ExtraFs: map[string]*system.FsStats{"ssd": {IOPS: &[2]float64{4, 2}}}},
		{IOPressure: &[6]float64{}, IOPS: &[2]float64{4, 2}, MaxIOPS: &[2]float64{9, 4}},
	}
	avg := records.AverageSystemStatsSlice(samples)
	require.Equal(t, &[6]float64{2, 2.5, 3.5, 0.5, 1, 1.5}, avg.IOPressure)
	require.Equal(t, &[6]float64{8, 7, 7, 5, 4, 3}, avg.MaxIOPressure)
	require.Equal(t, &[2]float64{3, 4}, avg.IOPS)
	require.Equal(t, &[2]float64{9, 6}, avg.MaxIOPS)
	require.Equal(t, &[2]float64{4, 2}, avg.ExtraFs["ssd"].IOPS)
	require.Equal(t, avg.MaxIOPressure, records.AverageSystemStatsSlice([]system.Stats{avg}).MaxIOPressure)
}

func TestMonitoringBatchedRollupsStayPerSystem(t *testing.T) {
	hub, err := tests.NewTestHub(t.TempDir())
	require.NoError(t, err)
	defer hub.Cleanup()
	user, err := tests.CreateUser(hub, "rollup@example.org", "testtesttest")
	require.NoError(t, err)
	expected := map[string]float64{}
	for i, value := range []float64{5, 35, 70} {
		sys, err := tests.CreateRecord(hub, "systems", map[string]any{"name": fmt.Sprintf("batch-%d", i), "host": "localhost", "port": fmt.Sprint(45381 + i), "users": []string{user.Id}})
		require.NoError(t, err)
		sys.Set("status", "up")
		require.NoError(t, hub.SaveNoValidate(sys))
		samples := 8
		if i < 2 {
			samples = 9
			expected[sys.Id] = value + 4
		}
		for n := range samples {
			v := value + float64(n)
			for table, payload := range map[string]any{
				"system_stats":    system.Stats{Cpu: v, IOPS: &[2]float64{0, v}},
				"container_stats": []map[string]any{{"n": "web", "c": v}},
			} {
				_, err = tests.CreateRecord(hub, table, map[string]any{"system": sys.Id, "type": "1m", "stats": payload})
				require.NoError(t, err)
			}
		}
	}
	records.NewRecordManager(hub).CreateLongerRecords()
	for _, table := range []string{"system_stats", "container_stats"} {
		rows, err := hub.FindRecordsByFilter(table, "type = '10m'", "", 10, 0)
		require.NoError(t, err)
		require.Len(t, rows, 2, table)
		for _, row := range rows {
			id := row.GetString("system")
			require.Contains(t, expected, id)
			if table == "system_stats" {
				var stats system.Stats
				require.NoError(t, row.UnmarshalJSONField("stats", &stats))
				require.Equal(t, expected[id], stats.Cpu)
				require.Equal(t, &[2]float64{0, expected[id]}, stats.IOPS)
				require.Equal(t, &[2]float64{0, expected[id] + 4}, stats.MaxIOPS)
			} else {
				var stats []map[string]any
				require.NoError(t, row.UnmarshalJSONField("stats", &stats))
				require.Len(t, stats, 1)
				require.Equal(t, expected[id], stats[0]["c"])
			}
		}
	}
}
