//go:build testing

package systems

import (
	"context"
	"fmt"
	"time"

	"github.com/henrygd/beszel/internal/common"
	entities "github.com/henrygd/beszel/internal/entities/system"
	"github.com/pocketbase/pocketbase/core"
)

// The hub integration tests create/replace systems and cleanup the test apps quickly.
// Background SMART fetching can outlive teardown and crash in PocketBase internals (nil DB).
//
// We keep the explicit SMART refresh endpoint / method available, but disable
// the automatic background fetch during tests.
func backgroundSmartFetchEnabled() bool { return false }

// TESTING ONLY: GetSystemCount returns the number of systems in the store
func (sm *SystemManager) GetSystemCount() int {
	return sm.systems.Length()
}

// TESTING ONLY: HasSystem checks if a system with the given ID exists in the store
func (sm *SystemManager) HasSystem(systemID string) bool {
	return sm.systems.Has(systemID)
}

// TESTING ONLY: GetSystemStatusFromStore returns the status of a system with the given ID
// Returns an empty string if the system doesn't exist
func (sm *SystemManager) GetSystemStatusFromStore(systemID string) string {
	sys, ok := sm.systems.GetOk(systemID)
	if !ok {
		return ""
	}
	return sys.statusValue()
}

// TESTING ONLY: GetSystemContextFromStore returns the context and cancel function for a system
func (sm *SystemManager) GetSystemContextFromStore(systemID string) (context.Context, context.CancelFunc, error) {
	sys, ok := sm.systems.GetOk(systemID)
	if !ok {
		return nil, nil, fmt.Errorf("no system")
	}
	return sys.ctx, sys.cancel, nil
}

// TESTING ONLY: GetSystemFromStore returns a store from the system
func (sm *SystemManager) GetSystemFromStore(systemID string) (*System, error) {
	sys, ok := sm.systems.GetOk(systemID)
	if !ok {
		return nil, fmt.Errorf("no system")
	}
	return sys, nil
}

// TESTING ONLY: GetAllSystemIDs returns a slice of all system IDs in the store
func (sm *SystemManager) GetAllSystemIDs() []string {
	data := sm.systems.GetAll()
	ids := make([]string, 0, len(data))
	for id := range data {
		ids = append(ids, id)
	}
	return ids
}

// TESTING ONLY: GetSystemData returns the combined data for a system with the given ID
// Returns nil if the system doesn't exist
// This method is intended for testing
func (sm *SystemManager) GetSystemData(systemID string) *entities.CombinedData {
	sys, ok := sm.systems.GetOk(systemID)
	if !ok {
		return nil
	}
	return sys.dataSnapshot()
}

// TESTING ONLY: GetSystemHostPort returns the host and port for a system with the given ID
// Returns empty strings if the system doesn't exist
func (sm *SystemManager) GetSystemHostPort(systemID string) (string, string) {
	sys, ok := sm.systems.GetOk(systemID)
	if !ok {
		return "", ""
	}
	return sys.Host, sys.Port
}

// TESTING ONLY: SetSystemStatusInDB sets the status of a system directly and updates the database record
// This is intended for testing
// Returns false if the system doesn't exist
func (sm *SystemManager) SetSystemStatusInDB(systemID string, status string) bool {
	if !sm.HasSystem(systemID) {
		return false
	}

	// Update the database record
	record, err := sm.hub.FindRecordById("systems", systemID)
	if err != nil {
		return false
	}

	record.Set("status", status)
	err = sm.hub.Save(record)
	if err != nil {
		return false
	}

	return true
}

// TESTING ONLY: RemoveAllSystems removes all systems from the store
func (sm *SystemManager) RemoveAllSystems() {
	sm.StopSampler()
	for _, system := range sm.systems.GetAll() {
		sm.RemoveSystem(system.Id)
	}
	sm.smartFetchMap.StopCleaner()
}

// ResetContextForTesting replaces the manager context for a new synctest bubble.
func (sm *SystemManager) ResetContextForTesting() {
	sm.lifecycleMu.Lock()
	sm.ctx, sm.cancel = context.WithCancel(context.Background())
	sm.stopped = false
	sm.lifecycleMu.Unlock()
}

func (s *System) StopUpdater() {
	s.cancel()
	s.waitForUpdater()
}

func (s *System) CreateRecords(data *entities.CombinedData) (*core.Record, error) {
	setDashboardGpuInfo(data)
	setDashboardMaxTemperature(data)
	s.setData(data)
	return s.createRecords(data)
}

// TESTING ONLY: SaveBackfilledHistory exposes saveBackfilledHistory for tests.
func SaveBackfilledHistory(app core.App, systemId string, samples []common.HistorySample, now time.Time) (int, error) {
	return saveBackfilledHistory(app, systemId, samples, now)
}

var HistoryStart = historyStart
var FetchHistory = fetchHistory

func (s *System) CheckHistory(request historyRequest) (int64, bool) {
	since, ok := s.beginHistoryCheck()
	if ok {
		s.historyBackfilling.Store(true)
		s.startBackfill(since, request)
		s.historyWG.Wait()
	}
	return since, s.historyBackfillNeeded.Load()
}

// ShutdownForTesting drains updaters even for integration tests that construct
// a Hub without calling Initialize to register the normal termination hook.
func (sm *SystemManager) ShutdownForTesting() {
	_ = sm.onTerminate(&core.TerminateEvent{App: sm.hub})
	sm.RemoveAllSystems()
}
