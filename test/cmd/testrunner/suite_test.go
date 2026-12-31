package main

import (
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestSuiteCommandsLocalPortFuzzRespectsQuickMode(t *testing.T) {
	for _, quick := range []bool{false, true} {
		opts := options{root: t.TempDir(), goExecutable: "go", bunExecutable: "bun", quick: quick}
		found := false
		for _, command := range suiteCommands(opts, t.TempDir()) {
			if command.Name != "fuzz-local-port-assignment" {
				continue
			}
			require.False(t, found, "fuzz stage should run only once")
			found = true
			require.Equal(t, "internal/hub", command.Subject)
			require.Equal(t, parserGoTest, command.Parser)
			require.Equal(t, 2*time.Minute, command.Timeout)
			require.Contains(t, command.Arguments, "-tags=testing")
			require.Contains(t, command.Arguments, "-fuzz=^FuzzParseLocalPortAssignment$")
			require.Contains(t, command.Arguments, "-fuzztime=5s")
			require.Contains(t, command.Arguments, "./internal/hub")
		}
		require.Equal(t, !quick, found)
	}
}

func TestSuiteCommands_frontendChecksUseDiagnosticParser(t *testing.T) {
	// Given
	opts := options{root: t.TempDir(), goExecutable: "go", bunExecutable: "bun", quick: true}

	// When
	commands := suiteCommands(opts, t.TempDir())

	// Then
	parsers := make(map[string]parserKind, len(commands))
	for _, command := range commands {
		parsers[command.Name] = command.Parser
	}
	require.Equal(t, parserDiagnostics, parsers["frontend-typecheck"])
	require.Equal(t, parserDiagnostics, parsers["frontend-lint"])
	require.Equal(t, parserDiagnostics, parsers["frontend-unit"])
}

func TestSuiteCommands_runsFrontendUnitTests(t *testing.T) {
	// Given
	opts := options{root: t.TempDir(), goExecutable: "go", bunExecutable: "bun", quick: true}

	// When
	commands := suiteCommands(opts, t.TempDir())

	// Then
	for _, command := range commands {
		if command.Name == "frontend-unit" {
			require.Equal(t, []string{"test", "--bail=1"}, command.Arguments)
			return
		}
	}
	require.Fail(t, "frontend-unit stage is missing")
}

func TestSuiteCommands_crossCompilesPlatformModules(t *testing.T) {
	// Given
	opts := options{root: t.TempDir(), goExecutable: "go", bunExecutable: "bun", quick: true}

	// When
	commands := suiteCommands(opts, t.TempDir())

	// Then
	platforms := make(map[string][]string)
	for _, command := range commands {
		if strings.HasPrefix(command.Name, "build-") {
			platforms[command.Name] = command.Environment
		}
	}
	require.Equal(t, []string{"GOOS=linux", "GOARCH=amd64", "CGO_ENABLED=0"}, platforms["build-linux-hub"])
	require.Equal(t, []string{"GOOS=linux", "GOARCH=amd64", "CGO_ENABLED=0"}, platforms["build-linux-agent"])
	require.Equal(t, []string{"GOOS=freebsd", "GOARCH=amd64", "CGO_ENABLED=0"}, platforms["build-freebsd-agent"])
	require.Equal(t, []string{"GOOS=darwin", "GOARCH=amd64", "CGO_ENABLED=0"}, platforms["build-darwin-agent"])
}
