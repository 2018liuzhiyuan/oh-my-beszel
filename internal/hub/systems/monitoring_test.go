//go:build testing

package systems

import (
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pocketbase/pocketbase/apis"
	"github.com/pocketbase/pocketbase/core"
	"github.com/pocketbase/pocketbase/tools/subscriptions"
	"github.com/stretchr/testify/require"
)

type metricTestClient struct {
	*subscriptions.DefaultClient
	messages []subscriptions.Message
}

func (c *metricTestClient) Send(m subscriptions.Message) { c.messages = append(c.messages, m) }

func TestMonitoringRealtimeIsolation(t *testing.T) {
	access := systemAccess{users: []string{"user-123"}}
	var subs []metricSubscriber
	for _, id := range []string{"user-123", "user-12", "other", ""} {
		c := &metricTestClient{DefaultClient: subscriptions.NewDefaultClient()}
		if id != "" {
			user := core.NewRecord(core.NewAuthCollection("users"))
			user.Id = id
			c.Set(apis.RealtimeClientAuthKey, user)
		}
		c.Subscribe("rt_metrics")
		subs = append(subs, metricSubscriber{c, "rt_metrics"})
	}
	sendMetrics(subs, access, []byte("one"))
	sendMetrics(subs, systemAccess{}, []byte("revoked"))
	subs[0].client.Unsubscribe("rt_metrics")
	sendMetrics(subs, access, []byte("unsubscribed"))
	require.Len(t, subs[0].client.(*metricTestClient).messages, 1)
	for _, sub := range subs[1:] {
		require.Empty(t, sub.client.(*metricTestClient).messages)
	}
	sendMetrics(subs, systemAccess{shared: true}, []byte("shared"))
	require.Len(t, subs[1].client.(*metricTestClient).messages, 1)
	require.Empty(t, subs[3].client.(*metricTestClient).messages)
}

func TestMonitoringSMARTBurst(t *testing.T) {
	sys, _ := newTestSystemWithHub(t)
	var winners atomic.Int32
	var wg sync.WaitGroup
	for i := range 256 {
		wg.Go(func() {
			if sys.beginSmartFetch(i%2 == 0) {
				winners.Add(1)
			}
		})
	}
	wg.Wait()
	require.Equal(t, int32(1), winners.Load())
	sys.recordSmartFetchResult(nil, 1)
	sys.smartFetching.Store(false)
	require.False(t, sys.beginSmartFetch(true))
	require.False(t, sys.beginSmartFetch(false))
	sys.manager.smartFetchMap.Set(sys.Id, smartFetchState{LastAttempt: time.Now().Add(-31 * time.Second).UnixMilli()}, time.Hour)
	require.False(t, sys.beginSmartFetch(false))
	require.True(t, sys.beginSmartFetch(true))
}
