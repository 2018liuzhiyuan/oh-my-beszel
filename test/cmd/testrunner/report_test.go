package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestWriteReportFiles_emits_json_and_markdown_with_failed_modules(t *testing.T) {
	// Given
	directory := t.TempDir()
	report := Report{
		StartedAt:  time.Date(2026, 8, 22, 1, 2, 3, 0, time.UTC),
		FinishedAt: time.Date(2026, 8, 22, 1, 2, 5, 0, time.UTC),
		Status:     statusFailed,
		GoVersion:  "go1.27.0",
		Platform:   "windows/amd64",
		Stages: []StageResult{{
			Name:   "race",
			Status: statusFailed,
			Modules: []ModuleResult{{
				Name:   "example/racy",
				Status: statusFailed,
				Issues: []Issue{{Kind: issueRace, Message: "race detector reported concurrent access"}},
			}},
		}},
	}

	// When
	jsonPath, markdownPath, err := writeReportFiles(directory, report)

	// Then
	require.NoError(t, err)
	require.Equal(t, filepath.Join(directory, "report.json"), jsonPath)
	require.Equal(t, filepath.Join(directory, "report.md"), markdownPath)
	jsonBytes, err := os.ReadFile(jsonPath)
	require.NoError(t, err)
	require.Contains(t, string(jsonBytes), `"status": "failed"`)
	markdownBytes, err := os.ReadFile(markdownPath)
	require.NoError(t, err)
	require.Contains(t, string(markdownBytes), "| race | failed |")
	require.Contains(t, string(markdownBytes), "| example/racy | race |")
}

func TestReportStatus_ignores_warnings_but_propagates_failures(t *testing.T) {
	// Given
	warningsOnly := []StageResult{{Name: "coverage", Status: statusWarning}}
	withFailure := []StageResult{{Name: "tests", Status: statusPassed}, {Name: "race", Status: statusFailed}}

	// When
	warningStatus := reportStatus(warningsOnly)
	failureStatus := reportStatus(withFailure)

	// Then
	require.Equal(t, statusWarning, warningStatus)
	require.Equal(t, statusFailed, failureStatus)
}
