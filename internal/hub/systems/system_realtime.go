package systems

import (
	"encoding/json"
	"strings"

	"github.com/henrygd/beszel/internal/common"
	"github.com/pocketbase/pocketbase/apis"
	"github.com/pocketbase/pocketbase/core"
	"github.com/pocketbase/pocketbase/tools/subscriptions"
)

type metricSubscriber struct {
	client subscriptions.Client
	topic  string
}

func (sub metricSubscriber) allowed(access systemAccess) bool {
	user, _ := sub.client.Get(apis.RealtimeClientAuthKey).(*core.Record)
	return access.allows(user) && sub.client.HasSubscription(sub.topic)
}

func (sm *SystemManager) onRealtimeSubscribeRequest(e *core.RealtimeSubscribeRequestEvent) error {
	if err := e.Next(); err != nil {
		return err
	}
	if len(e.Client.Subscriptions("rt_metrics")) > 0 {
		sm.realtimeActive.Store(true)
	}
	return nil
}

// Use the broker as the source of truth, including disconnects and topic changes.
// Group by system so multiple viewers never multiply agent requests.
func (sm *SystemManager) fetchRealtimeDataAndNotify() {
	targets := make(map[*System][]metricSubscriber)
	for _, client := range sm.hub.SubscriptionsBroker().Clients() {
		for topic, options := range client.Subscriptions("rt_metrics") {
			if name, _, _ := strings.Cut(topic, "?"); name != "rt_metrics" {
				continue
			}
			sys, err := sm.GetSystem(options.Query["system"])
			if err == nil {
				targets[sys] = append(targets[sys], metricSubscriber{client, topic})
			}
		}
	}
	for sys, subs := range targets {
		sm.realtimeActive.Store(true)
		if sys.statusValue() != up || !sys.realtimeFetching.CompareAndSwap(false, true) {
			continue
		}
		go func() {
			defer sys.realtimeFetching.Store(false)
			access := sys.access(sm.hub)
			for _, sub := range subs {
				if !sub.allowed(access) {
					continue
				}
				data, err := sys.fetchDataFromAgent(common.DataRequestOptions{CacheTimeMs: 1000})
				if err != nil {
					return
				}
				sys.setData(data)
				payload, err := json.Marshal(data)
				if err == nil {
					// Membership or client identity can change during a slow agent request.
					sendMetrics(subs, sys.access(sm.hub), payload)
				}
				return
			}
		}()
	}
}

func sendMetrics(subs []metricSubscriber, access systemAccess, payload []byte) {
	for _, sub := range subs {
		if sub.allowed(access) {
			sub.client.Send(subscriptions.Message{Name: sub.topic, Data: payload})
		}
	}
}
