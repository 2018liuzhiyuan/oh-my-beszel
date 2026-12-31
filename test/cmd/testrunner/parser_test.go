package main

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestParseGoTestEvents_reports_package_failures_and_races(t *testing.T) {
	// Given
	stream := strings.Join([]string{
		`{"Action":"run","Package":"example/healthy"}`,
		`{"Action":"pass","Package":"example/healthy","Elapsed":0.25}`,
		`{"Action":"run","Package":"example/racy"}`,
		`{"Action":"output","Package":"example/racy","Output":"WARNING: DATA RACE\n"}`,
		`{"Action":"fail","Package":"example/racy","Elapsed":1.5}`,
	}, "\n")

	// When
	modules, err := parseGoTestEvents(strings.NewReader(stream))

	// Then
	require.NoError(t, err)
	require.Equal(t, []ModuleResult{
		{Name: "example/healthy", Status: statusPassed, DurationSeconds: 0.25},
		{
			Name:            "example/racy",
			Status:          statusFailed,
			DurationSeconds: 1.5,
			Issues:          []Issue{{Kind: issueRace, Message: "race detector reported concurrent access"}},
		},
	}, modules)
}

func TestParseGoTestEvents_keeps_declaration_only_packages_neutral(t *testing.T) {
	// Given
	stream := strings.Join([]string{
		`{"Action":"output","Package":"example/empty","Output":"?   example/empty [no test files]\n"}`,
		`{"Action":"skip","Package":"example/empty","Elapsed":0}`,
	}, "\n")

	// When
	modules, err := parseGoTestEvents(strings.NewReader(stream))

	// Then
	require.NoError(t, err)
	require.Equal(t, []ModuleResult{{Name: "example/empty", Status: statusPassed}}, modules)
}

func TestParseBenchmarkOutput_enforces_latency_memory_and_allocation_budgets(t *testing.T) {
	// Given
	output := strings.Join([]string{
		"BenchmarkFast-16 1000 80 ns/op 16 B/op 1 allocs/op",
		"BenchmarkSlow-16 1000 250 ns/op 96 B/op 4 allocs/op",
	}, "\n")
	budgets := map[string]PerformanceBudget{
		"BenchmarkFast": {MaxNsPerOp: 100, MaxBytesPerOp: 32, MaxAllocsPerOp: 2},
		"BenchmarkSlow": {MaxNsPerOp: 200, MaxBytesPerOp: 64, MaxAllocsPerOp: 3},
	}

	// When
	benchmarks := parseBenchmarkOutput(output, budgets)

	// Then
	require.Len(t, benchmarks, 2)
	require.Equal(t, statusPassed, benchmarks[0].Status)
	require.Equal(t, statusFailed, benchmarks[1].Status)
	require.ElementsMatch(t, []string{"latency", "memory", "allocations"}, benchmarks[1].ExceededBudgets)
}

func TestParseBenchmarkOutput_reports_missing_required_benchmarks(t *testing.T) {
	// Given
	budgets := map[string]PerformanceBudget{
		"BenchmarkRequired": {MaxNsPerOp: 100},
	}

	// When
	benchmarks := parseBenchmarkOutput("PASS\n", budgets)

	// Then
	require.Equal(t, []BenchmarkResult{{
		Name:            "BenchmarkRequired",
		Status:          statusFailed,
		ExceededBudgets: []string{"missing"},
	}}, benchmarks)
}

func TestParseDiagnosticOutput_attributes_typescript_and_biome_errors_to_files(t *testing.T) {
	// Given
	output := strings.Join([]string{
		"src/components/router.tsx(12,4): error TS2554: Expected 2 arguments, but got 3.",
		`src\components\login\login.tsx:57:52 lint/suspicious/noDoubleEquals FIXABLE`,
		"Found 2 errors.",
	}, "\n")

	// When
	modules, err := parseDiagnosticOutput(strings.NewReader(output))

	// Then
	require.NoError(t, err)
	require.Equal(t, []ModuleResult{
		{
			Name:   "src/components/login/login.tsx",
			Status: statusFailed,
			Issues: []Issue{{Kind: issueStaticAnalysis, Message: "lint/suspicious/noDoubleEquals FIXABLE"}},
		},
		{
			Name:   "src/components/router.tsx",
			Status: statusFailed,
			Issues: []Issue{{Kind: issueStaticAnalysis, Message: "error TS2554: Expected 2 arguments, but got 3."}},
		},
	}, modules)
}
