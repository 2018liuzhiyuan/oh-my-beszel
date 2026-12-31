package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

type options struct {
	goExecutable  string
	bunExecutable string
	quick         bool
	root          string
}

func main() {
	os.Exit(run())
}

func run() int {
	opts, err := parseOptions()
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}
	config, err := loadConfig(filepath.Join(opts.root, "test", "config.json"))
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}

	started := time.Now()
	runID := started.UTC().Format("20060102-150405")
	reportDirectory := filepath.Join(opts.root, "test", "reports", runID)
	artifactsDirectory := filepath.Join(opts.root, "test", "artifacts", runID)
	if err := os.MkdirAll(artifactsDirectory, 0o755); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}

	runner := commandRunner{
		artifactsDirectory: artifactsDirectory,
		environment:        suiteEnvironment(opts.goExecutable),
		budgets:            config.PerformanceBudgets,
	}
	stages := make([]StageResult, 0, 14)
	for _, spec := range suiteCommands(opts, artifactsDirectory) {
		fmt.Printf("[%s] running\n", spec.Name)
		stage := runner.run(spec)
		fmt.Printf("[%s] %s (%.2fs)\n", spec.Name, stage.Status, stage.DurationSeconds)
		stages = append(stages, stage)
	}

	goVersion := commandOutput(opts.goExecutable, "version")
	report := Report{
		StartedAt: started, FinishedAt: time.Now(), Status: reportStatus(stages),
		GoVersion: goVersion, Platform: runtime.GOOS + "/" + runtime.GOARCH, Stages: stages,
	}
	jsonPath, markdownPath, err := writeReportFiles(reportDirectory, report)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}
	paths := reportPaths{json: jsonPath, markdown: markdownPath}
	if err := writeLatestPointers(opts.root, report, paths); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 2
	}
	fmt.Printf("JSON report: %s\nMarkdown report: %s\n", jsonPath, markdownPath)
	if report.Status == statusFailed {
		return 1
	}
	return 0
}

func parseOptions() (options, error) {
	var opts options
	flag.StringVar(&opts.goExecutable, "go", "", "path to go executable")
	flag.StringVar(&opts.bunExecutable, "bun", "", "path to bun executable")
	flag.BoolVar(&opts.quick, "quick", false, "skip race detector and fuzzing")
	flag.Parse()

	root, err := os.Getwd()
	if err != nil {
		return opts, fmt.Errorf("get working directory: %w", err)
	}
	if _, err := os.Stat(filepath.Join(root, "go.mod")); err != nil {
		return opts, fmt.Errorf("run from repository root: %w", err)
	}
	opts.root = root
	if opts.goExecutable == "" {
		opts.goExecutable, err = exec.LookPath("go")
		if err != nil {
			return opts, fmt.Errorf("locate go executable: %w", err)
		}
	}
	if opts.bunExecutable == "" {
		opts.bunExecutable, _ = exec.LookPath("bun")
	}
	return opts, nil
}

func loadConfig(path string) (SuiteConfig, error) {
	contents, err := os.ReadFile(path)
	if err != nil {
		return SuiteConfig{}, fmt.Errorf("read suite config: %w", err)
	}
	var config SuiteConfig
	if err := json.Unmarshal(contents, &config); err != nil {
		return SuiteConfig{}, fmt.Errorf("parse suite config: %w", err)
	}
	return config, nil
}

func suiteEnvironment(goExecutable string) []string {
	environment := append([]string(nil), os.Environ()...)
	environment = append(environment, "GOEXPERIMENT=nojsonv2")
	goRoot := filepath.Dir(filepath.Dir(goExecutable))
	environment = append(environment, "GOROOT="+goRoot)
	return environment
}

func commandOutput(executable string, arguments ...string) string {
	output, err := exec.Command(executable, arguments...).Output()
	if err != nil {
		return "unknown"
	}
	return strings.TrimSpace(string(output))
}
