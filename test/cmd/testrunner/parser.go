package main

import (
	"bufio"
	"encoding/json"
	"io"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

type goTestEvent struct {
	Action  string  `json:"Action"`
	Package string  `json:"Package"`
	Output  string  `json:"Output"`
	Elapsed float64 `json:"Elapsed"`
}

type benchmarkSample struct {
	latency     float64
	bytes       float64
	allocations float64
}

var benchmarkLinePattern = regexp.MustCompile(`^(Benchmark\S+?)(?:-\d+)?\s+\d+\s+([\d.]+)\s+ns/op(?:\s+([\d.]+)\s+B/op\s+([\d.]+)\s+allocs/op)?`)
var diagnosticLinePattern = regexp.MustCompile(`^(.+?\.(?:[cm]?[jt]sx?))(?:\(\d+,\d+\)|:\d+:\d+):?\s+(.+)$`)

func parseGoTestEvents(reader io.Reader) ([]ModuleResult, error) {
	modules := make(map[string]*ModuleResult)
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		var event goTestEvent
		if err := json.Unmarshal(scanner.Bytes(), &event); err != nil {
			continue
		}
		if event.Package == "" {
			continue
		}
		module := modules[event.Package]
		if module == nil {
			module = &ModuleResult{Name: event.Package, Status: statusPassed}
			modules[event.Package] = module
		}
		module.DurationSeconds = max(module.DurationSeconds, event.Elapsed)
		switch event.Action {
		case "fail":
			module.Status = statusFailed
		case "output":
			classifyGoTestOutput(module, event.Output)
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}

	results := make([]ModuleResult, 0, len(modules))
	for _, module := range modules {
		results = append(results, *module)
	}
	sort.Slice(results, func(i, j int) bool { return results[i].Name < results[j].Name })
	return results, nil
}

func classifyGoTestOutput(module *ModuleResult, output string) {
	if strings.Contains(output, "WARNING: DATA RACE") {
		module.Status = statusFailed
		appendIssue(module, Issue{Kind: issueRace, Message: "race detector reported concurrent access"})
	}
	if strings.Contains(output, "panic:") || strings.Contains(output, "fatal error:") {
		module.Status = statusFailed
		appendIssue(module, Issue{Kind: issuePanic, Message: "test process panicked"})
	}
}

func appendIssue(module *ModuleResult, issue Issue) {
	for _, existing := range module.Issues {
		if existing.Kind == issue.Kind {
			return
		}
	}
	module.Issues = append(module.Issues, issue)
}

func parseDiagnosticOutput(reader io.Reader) ([]ModuleResult, error) {
	modules := make(map[string]*ModuleResult)
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		matches := diagnosticLinePattern.FindStringSubmatch(strings.TrimSpace(scanner.Text()))
		if len(matches) == 0 {
			continue
		}
		name := strings.ReplaceAll(matches[1], `\`, "/")
		module := modules[name]
		if module == nil {
			module = &ModuleResult{Name: name, Status: statusFailed}
			modules[name] = module
		}
		appendIssue(module, Issue{Kind: issueStaticAnalysis, Message: matches[2]})
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}

	results := make([]ModuleResult, 0, len(modules))
	for _, module := range modules {
		results = append(results, *module)
	}
	sort.Slice(results, func(i, j int) bool { return results[i].Name < results[j].Name })
	return results, nil
}

func parseBenchmarkOutput(output string, budgets map[string]PerformanceBudget) []BenchmarkResult {
	samples := make(map[string][]benchmarkSample)
	for _, line := range strings.Split(output, "\n") {
		matches := benchmarkLinePattern.FindStringSubmatch(strings.TrimSpace(line))
		if len(matches) == 0 {
			continue
		}
		name := matches[1]
		samples[name] = append(samples[name], benchmarkSample{
			latency:     parseMetric(matches[2]),
			bytes:       parseMetric(matches[3]),
			allocations: parseMetric(matches[4]),
		})
	}

	results := make([]BenchmarkResult, 0, len(budgets))
	for name, budget := range budgets {
		values := samples[name]
		result := BenchmarkResult{Name: name, Status: statusPassed}
		if len(values) == 0 {
			result.Status = statusFailed
			result.ExceededBudgets = []string{"missing"}
			results = append(results, result)
			continue
		}
		for _, sample := range values {
			result.NsPerOp += sample.latency
			result.BytesPerOp += sample.bytes
			result.AllocsPerOp += sample.allocations
		}
		count := float64(len(values))
		result.NsPerOp /= count
		result.BytesPerOp /= count
		result.AllocsPerOp /= count
		result.ExceededBudgets = exceededBudgets(result, budget)
		if len(result.ExceededBudgets) > 0 {
			result.Status = statusFailed
		}
		results = append(results, result)
	}
	sort.Slice(results, func(i, j int) bool { return results[i].Name < results[j].Name })
	return results
}

func parseMetric(value string) float64 {
	metric, _ := strconv.ParseFloat(value, 64)
	return metric
}

func exceededBudgets(result BenchmarkResult, budget PerformanceBudget) []string {
	exceeded := make([]string, 0, 3)
	if budget.MaxNsPerOp >= 0 && result.NsPerOp > budget.MaxNsPerOp {
		exceeded = append(exceeded, "latency")
	}
	if budget.MaxBytesPerOp >= 0 && result.BytesPerOp > budget.MaxBytesPerOp {
		exceeded = append(exceeded, "memory")
	}
	if budget.MaxAllocsPerOp >= 0 && result.AllocsPerOp > budget.MaxAllocsPerOp {
		exceeded = append(exceeded, "allocations")
	}
	return exceeded
}
