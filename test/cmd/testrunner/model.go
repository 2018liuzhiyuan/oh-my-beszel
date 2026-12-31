package main

import "time"

type Status string

const (
	statusPassed  Status = "passed"
	statusFailed  Status = "failed"
	statusWarning Status = "warning"
)

type IssueKind string

const (
	issueRace           IssueKind = "race"
	issuePanic          IssueKind = "panic"
	issueStaticAnalysis IssueKind = "static_analysis"
	issueCommand        IssueKind = "command_failure"
	issueTimeout        IssueKind = "timeout"
)

type Issue struct {
	Kind    IssueKind `json:"kind"`
	Message string    `json:"message"`
}

type ModuleResult struct {
	Name            string  `json:"name"`
	Status          Status  `json:"status"`
	DurationSeconds float64 `json:"durationSeconds,omitempty"`
	Issues          []Issue `json:"issues,omitempty"`
}

type PerformanceBudget struct {
	MaxNsPerOp     float64 `json:"maxNsPerOp"`
	MaxBytesPerOp  float64 `json:"maxBytesPerOp"`
	MaxAllocsPerOp float64 `json:"maxAllocsPerOp"`
}

type BenchmarkResult struct {
	Name            string   `json:"name"`
	Status          Status   `json:"status"`
	NsPerOp         float64  `json:"nsPerOp,omitempty"`
	BytesPerOp      float64  `json:"bytesPerOp,omitempty"`
	AllocsPerOp     float64  `json:"allocsPerOp,omitempty"`
	ExceededBudgets []string `json:"exceededBudgets,omitempty"`
}

type StageResult struct {
	Name            string            `json:"name"`
	Status          Status            `json:"status"`
	DurationSeconds float64           `json:"durationSeconds"`
	ExitCode        int               `json:"exitCode"`
	LogPath         string            `json:"logPath,omitempty"`
	Modules         []ModuleResult    `json:"modules,omitempty"`
	Benchmarks      []BenchmarkResult `json:"benchmarks,omitempty"`
}

type Report struct {
	StartedAt  time.Time     `json:"startedAt"`
	FinishedAt time.Time     `json:"finishedAt"`
	Status     Status        `json:"status"`
	GoVersion  string        `json:"goVersion"`
	Platform   string        `json:"platform"`
	Stages     []StageResult `json:"stages"`
}

type SuiteConfig struct {
	PerformanceBudgets map[string]PerformanceBudget `json:"performanceBudgets"`
}
