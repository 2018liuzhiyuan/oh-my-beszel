package contracts_test

import (
	"bytes"
	"encoding/json"
	"io"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/henrygd/beszel/internal/hub/utils"
	"github.com/henrygd/beszel/internal/migrations"
	"github.com/stretchr/testify/require"
)

type listedPackage struct {
	ImportPath   string
	TestGoFiles  []string
	XTestGoFiles []string
}

func TestProductionPackages_haveDirectOrCentralTestCoverage(t *testing.T) {
	// Given
	centralCoverage := map[string]string{
		"github.com/henrygd/beszel/agent/zfs":                   "platform contract and Linux build smoke tests",
		"github.com/henrygd/beszel/internal/beszel":             "version compatibility contract",
		"github.com/henrygd/beszel/internal/cmd/hub":            "Hub build and browser E2E",
		"github.com/henrygd/beszel/internal/common":             "WebSocket and SSH wire contracts",
		"github.com/henrygd/beszel/internal/entities/container": "CPU boundary and performance contracts",
		"github.com/henrygd/beszel/internal/hub/utils":          "environment precedence contract",
		"github.com/henrygd/beszel/internal/site":               "embedded frontend contract and browser E2E",
		"github.com/henrygd/beszel/internal/users":              "Hub first-user API integration tests",
	}
	repositoryRoot, err := filepath.Abs(filepath.Join("..", ".."))
	require.NoError(t, err)
	command := exec.Command("go", "list", "-tags=testing", "-json", "./...")
	command.Dir = repositoryRoot
	var stdout bytes.Buffer
	var stderr bytes.Buffer
	command.Stdout = &stdout
	command.Stderr = &stderr

	// When
	err = command.Run()
	require.NoError(t, err, stderr.String())
	decoder := json.NewDecoder(bytes.NewReader(stdout.Bytes()))
	seenCentralCoverage := make([]string, 0, len(centralCoverage))
	uncovered := make([]string, 0)
	for {
		var pkg listedPackage
		err := decoder.Decode(&pkg)
		if err == io.EOF {
			break
		}
		require.NoError(t, err)
		if strings.Contains(pkg.ImportPath, "/test/") || strings.HasSuffix(pkg.ImportPath, "/internal/tests") {
			continue
		}
		if len(pkg.TestGoFiles)+len(pkg.XTestGoFiles) > 0 {
			continue
		}
		if _, covered := centralCoverage[pkg.ImportPath]; covered {
			seenCentralCoverage = append(seenCentralCoverage, pkg.ImportPath)
			continue
		}
		uncovered = append(uncovered, pkg.ImportPath)
	}
	slices.Sort(uncovered)
	slices.Sort(seenCentralCoverage)
	expectedCentralCoverage := make([]string, 0, len(centralCoverage))
	for importPath := range centralCoverage {
		expectedCentralCoverage = append(expectedCentralCoverage, importPath)
	}
	slices.Sort(expectedCentralCoverage)

	// Then
	require.Empty(t, uncovered, "production packages must have package tests or an explicit central contract")
	require.Equal(t, expectedCentralCoverage, seenCentralCoverage, "central coverage entries must name existing untested packages")
}

func TestHubEnvironment_prefixedValuesOverrideLegacyValues(t *testing.T) {
	// Given
	const key = "TEST_MODULE_ENV_PRECEDENCE"
	t.Setenv(key, "legacy")
	t.Setenv("BESZEL_HUB_"+key, "prefixed")
	readers := []struct {
		name string
		read func(string) (string, bool)
	}{
		{name: "hub utility", read: utils.GetEnv},
		{name: "migration utility", read: migrations.GetEnv},
	}

	for _, reader := range readers {
		t.Run(reader.name, func(t *testing.T) {
			// When
			value, exists := reader.read(key)

			// Then
			require.True(t, exists)
			require.Equal(t, "prefixed", value)
		})
	}
}
