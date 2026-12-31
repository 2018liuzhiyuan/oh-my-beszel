//go:build windows

package contracts_test

import (
	"errors"
	"testing"

	"github.com/henrygd/beszel/agent/zfs"
	"github.com/stretchr/testify/require"
)

func TestZFS_reportsUnsupportedOnWindows(t *testing.T) {
	// Given / When
	size, err := zfs.ARCSize()

	// Then
	require.Zero(t, size)
	require.ErrorIs(t, err, errors.ErrUnsupported)
}
