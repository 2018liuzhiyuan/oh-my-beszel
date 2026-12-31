package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"time"
)

type parserKind uint8

const (
	parserNone parserKind = iota
	parserGoTest
	parserBenchmark
	parserDiagnostics
)

type commandSpec struct {
	Name             string
	Subject          string
	Executable       string
	Arguments        []string
	Environment      []string
	WorkingDirectory string
	Timeout          time.Duration
	Parser           parserKind
}

type commandRunner struct {
	artifactsDirectory string
	environment        []string
	budgets            map[string]PerformanceBudget
}

type stageFailure struct {
	logPath string
	kind    IssueKind
	message string
}

func (runner commandRunner) run(spec commandSpec) StageResult {
	started := time.Now()
	logPath := filepath.Join(runner.artifactsDirectory, safeFilename(spec.Name)+".log")
	stage := StageResult{Name: spec.Name, Status: statusPassed, LogPath: logPath}

	logFile, err := os.Create(logPath)
	if err != nil {
		return failedStage(spec, started, stageFailure{
			logPath: logPath, kind: issueCommand, message: fmt.Sprintf("create log: %v", err),
		})
	}
	ctx, cancel := context.WithTimeout(context.Background(), spec.Timeout)
	defer cancel()
	command := exec.CommandContext(ctx, spec.Executable, spec.Arguments...)
	command.Dir = spec.WorkingDirectory
	command.Env = append(append([]string(nil), runner.environment...), spec.Environment...)
	command.Stdout = logFile
	command.Stderr = logFile
	err = command.Run()
	if closeErr := logFile.Close(); err == nil && closeErr != nil {
		err = fmt.Errorf("close stage log: %w", closeErr)
	}
	stage.DurationSeconds = time.Since(started).Seconds()
	stage.ExitCode = commandExitCode(err)
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		stage.ExitCode = 124
		stage.Status = statusFailed
		stage.Modules = []ModuleResult{{
			Name: spec.Subject, Status: statusFailed,
			Issues: []Issue{{Kind: issueTimeout, Message: "stage exceeded its configured timeout"}},
		}}
	} else if err != nil {
		stage.Status = statusFailed
	}

	if parseErr := runner.parseStageLog(&stage, spec); parseErr != nil {
		stage.Status = statusFailed
		stage.Modules = append(stage.Modules, ModuleResult{
			Name: spec.Subject, Status: statusFailed,
			Issues: []Issue{{Kind: issueCommand, Message: parseErr.Error()}},
		})
	}
	if stage.Status == statusFailed && len(stage.Modules) == 0 && spec.Subject != "" {
		stage.Modules = []ModuleResult{{
			Name: spec.Subject, Status: statusFailed,
			Issues: []Issue{{Kind: issueCommand, Message: "command exited unsuccessfully; see stage log"}},
		}}
	}
	return stage
}

func (runner commandRunner) parseStageLog(stage *StageResult, spec commandSpec) error {
	if spec.Parser == parserNone {
		return nil
	}
	file, err := os.Open(stage.LogPath)
	if err != nil {
		return fmt.Errorf("open stage log: %w", err)
	}
	defer file.Close()

	switch spec.Parser {
	case parserGoTest:
		modules, err := parseGoTestEvents(file)
		if err != nil {
			return fmt.Errorf("parse Go test events: %w", err)
		}
		stage.Modules = modules
		promoteModuleStatus(stage)
	case parserBenchmark:
		contents, err := io.ReadAll(file)
		if err != nil {
			return fmt.Errorf("read benchmark log: %w", err)
		}
		stage.Benchmarks = parseBenchmarkOutput(string(contents), runner.budgets)
		for _, benchmark := range stage.Benchmarks {
			if benchmark.Status == statusFailed {
				stage.Status = statusFailed
				break
			}
		}
	case parserDiagnostics:
		modules, err := parseDiagnosticOutput(file)
		if err != nil {
			return fmt.Errorf("parse diagnostics: %w", err)
		}
		stage.Modules = modules
		promoteModuleStatus(stage)
	}
	return nil
}

func promoteModuleStatus(stage *StageResult) {
	for _, module := range stage.Modules {
		if module.Status == statusFailed {
			stage.Status = statusFailed
			return
		}
		if module.Status == statusWarning && stage.Status == statusPassed {
			stage.Status = statusWarning
		}
	}
}

func failedStage(spec commandSpec, started time.Time, failure stageFailure) StageResult {
	return StageResult{
		Name: spec.Name, Status: statusFailed, ExitCode: 1,
		DurationSeconds: time.Since(started).Seconds(), LogPath: failure.logPath,
		Modules: []ModuleResult{{
			Name: spec.Subject, Status: statusFailed,
			Issues: []Issue{{Kind: failure.kind, Message: failure.message}},
		}},
	}
}

func commandExitCode(err error) int {
	if err == nil {
		return 0
	}
	var exitError *exec.ExitError
	if errors.As(err, &exitError) {
		return exitError.ExitCode()
	}
	return 1
}

func safeFilename(value string) string {
	result := make([]rune, 0, len(value))
	for _, character := range value {
		switch character {
		case '/', '\\', ':', ' ':
			result = append(result, '-')
		default:
			result = append(result, character)
		}
	}
	return string(result)
}
