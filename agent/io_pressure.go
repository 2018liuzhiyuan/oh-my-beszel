package agent

import (
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// The Agent lock protects this cache across all reporting intervals.
// Never mutate a published array: earlier snapshots may still reference it.
type ioPressureCache struct {
	next  time.Time
	value *[6]float64
}

func (c *ioPressureCache) read(now time.Time) *[6]float64 {
	if now.Before(c.next) {
		return c.value
	}
	proc := os.Getenv("HOST_PROC")
	if proc == "" {
		proc = "/proc"
	}
	data, err := os.ReadFile(filepath.Join(proc, "pressure", "io"))
	c.value = nil
	if err == nil {
		c.value = parseIOPressure(string(data))
	}
	c.next = now.Add(10 * time.Second)
	if c.value == nil {
		c.next = now.Add(time.Minute)
	}
	return c.value
}

func parseIOPressure(data string) *[6]float64 {
	var values [6]float64
	var seen [6]bool
	for line := range strings.Lines(data) {
		fields := strings.Fields(line)
		if len(fields) == 0 {
			continue
		}
		offset := 0
		switch fields[0] {
		case "full":
			offset = 3
		case "some":
		default:
			continue
		}
		for _, field := range fields[1:] {
			key, raw, _ := strings.Cut(field, "=")
			i := offset
			switch key {
			case "avg10":
			case "avg60":
				i++
			case "avg300":
				i += 2
			default:
				continue
			}
			v, err := strconv.ParseFloat(raw, 64)
			if err != nil || math.IsNaN(v) || v < 0 || v > 100 || seen[i] {
				return nil
			}
			values[i], seen[i] = v, true
		}
	}
	for _, ok := range seen {
		if !ok {
			return nil
		}
	}
	return &values
}
