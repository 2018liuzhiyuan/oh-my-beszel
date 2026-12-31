package contracts_test

import (
	"io/fs"
	"testing"

	"github.com/fxamacker/cbor/v2"
	"github.com/henrygd/beszel/internal/common"
	"github.com/henrygd/beszel/internal/site"
	"github.com/stretchr/testify/require"
)

func TestWebSocketActions_keep_wire_compatible_values(t *testing.T) {
	require.Equal(t, common.WebSocketAction(0), common.GetData)
	require.Equal(t, common.WebSocketAction(1), common.CheckFingerprint)
	require.Equal(t, common.WebSocketAction(2), common.GetContainerLogs)
	require.Equal(t, common.WebSocketAction(3), common.GetContainerInfo)
	require.Equal(t, common.WebSocketAction(4), common.GetSmartData)
	require.Equal(t, common.WebSocketAction(5), common.GetSystemdInfo)
}

func TestWebSocketProtocol_roundtrips_generic_requests_and_responses(t *testing.T) {
	requestID := uint32(0)
	originalRequest := common.HubRequest[common.DataRequestOptions]{
		Action: common.GetData,
		Data: common.DataRequestOptions{
			CacheTimeMs:    65535,
			IncludeDetails: true,
		},
		Id: &requestID,
	}

	encodedRequest, err := cbor.Marshal(originalRequest)
	require.NoError(t, err)
	var decodedRequest common.HubRequest[common.DataRequestOptions]
	require.NoError(t, cbor.Unmarshal(encodedRequest, &decodedRequest))
	require.Equal(t, originalRequest, decodedRequest)

	payload, err := cbor.Marshal(map[string]string{"message": "边界值"})
	require.NoError(t, err)
	originalResponse := common.AgentResponse{Id: &requestID, Data: payload, SmartComplete: true}
	encodedResponse, err := cbor.Marshal(originalResponse)
	require.NoError(t, err)
	var decodedResponse common.AgentResponse
	require.NoError(t, cbor.Unmarshal(encodedResponse, &decodedResponse))
	require.Equal(t, originalResponse, decodedResponse)
}

func TestSSHDefaults_remain_restrictive_and_explicit(t *testing.T) {
	require.Equal(t, []string{"curve25519-sha256"}, common.DefaultKeyExchanges)
	require.Equal(t, []string{"hmac-sha2-256-etm@openssh.com"}, common.DefaultMACs)
	require.Equal(t, []string{"chacha20-poly1305@openssh.com"}, common.DefaultCiphers)
}

func TestEmbeddedSite_contains_readable_index(t *testing.T) {
	info, err := fs.Stat(site.DistDirFS, "index.html")
	require.NoError(t, err)
	require.False(t, info.IsDir())

	contents, err := fs.ReadFile(site.DistDirFS, "index.html")
	require.NoError(t, err)
	require.NotEmpty(t, contents)
}
