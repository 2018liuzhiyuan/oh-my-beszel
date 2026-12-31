package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

func reportStatus(stages []StageResult) Status {
	status := statusPassed
	for _, stage := range stages {
		if stage.Status == statusFailed {
			return statusFailed
		}
		if stage.Status == statusWarning {
			status = statusWarning
		}
	}
	return status
}

func writeReportFiles(directory string, report Report) (string, string, error) {
	if err := os.MkdirAll(directory, 0o755); err != nil {
		return "", "", fmt.Errorf("create report directory: %w", err)
	}

	jsonBytes, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return "", "", fmt.Errorf("encode JSON report: %w", err)
	}
	jsonBytes = append(jsonBytes, '\n')
	jsonPath := filepath.Join(directory, "report.json")
	if err := os.WriteFile(jsonPath, jsonBytes, 0o644); err != nil {
		return "", "", fmt.Errorf("write JSON report: %w", err)
	}

	markdownPath := filepath.Join(directory, "report.md")
	if err := os.WriteFile(markdownPath, []byte(renderMarkdown(report)), 0o644); err != nil {
		return "", "", fmt.Errorf("write Markdown report: %w", err)
	}
	return jsonPath, markdownPath, nil
}

func renderMarkdown(report Report) string {
	var output strings.Builder
	fmt.Fprintf(&output, "# Automated test report\n\n")
	fmt.Fprintf(&output, "- Status: `%s`\n", report.Status)
	fmt.Fprintf(&output, "- Platform: `%s`\n", report.Platform)
	fmt.Fprintf(&output, "- Go: `%s`\n", report.GoVersion)
	fmt.Fprintf(&output, "- Started: `%s`\n", report.StartedAt.Format("2006-01-02 15:04:05Z07:00"))
	fmt.Fprintf(&output, "- Finished: `%s`\n\n", report.FinishedAt.Format("2006-01-02 15:04:05Z07:00"))

	output.WriteString("## Stages\n\n")
	output.WriteString("| Stage | Status | Seconds | Exit code | Log |\n")
	output.WriteString("|---|---:|---:|---:|---|\n")
	for _, stage := range report.Stages {
		fmt.Fprintf(&output, "| %s | %s | %.2f | %d | %s |\n",
			markdownCell(stage.Name), stage.Status, stage.DurationSeconds, stage.ExitCode, markdownCell(stage.LogPath))
	}

	output.WriteString("\n## Abnormal modules\n\n")
	output.WriteString("| Module | Issue | Stage | Detail |\n")
	output.WriteString("|---|---|---|---|\n")
	abnormalCount := 0
	for _, stage := range report.Stages {
		for _, module := range stage.Modules {
			for _, issue := range module.Issues {
				fmt.Fprintf(&output, "| %s | %s | %s | %s |\n",
					markdownCell(module.Name), issue.Kind, markdownCell(stage.Name), markdownCell(issue.Message))
				abnormalCount++
			}
			if module.Status == statusFailed && len(module.Issues) == 0 {
				fmt.Fprintf(&output, "| %s | test_failure | %s | see stage log |\n",
					markdownCell(module.Name), markdownCell(stage.Name))
				abnormalCount++
			}
		}
		for _, benchmark := range stage.Benchmarks {
			if benchmark.Status != statusFailed {
				continue
			}
			fmt.Fprintf(&output, "| %s | performance | %s | exceeded: %s |\n",
				markdownCell(benchmark.Name), markdownCell(stage.Name), markdownCell(strings.Join(benchmark.ExceededBudgets, ", ")))
			abnormalCount++
		}
	}
	if abnormalCount == 0 {
		output.WriteString("| - | - | - | No abnormal modules |\n")
	}

	output.WriteString("\n## Performance\n\n")
	output.WriteString("| Benchmark | Status | ns/op | B/op | allocs/op |\n")
	output.WriteString("|---|---:|---:|---:|---:|\n")
	for _, stage := range report.Stages {
		for _, benchmark := range stage.Benchmarks {
			fmt.Fprintf(&output, "| %s | %s | %.2f | %.2f | %.2f |\n",
				markdownCell(benchmark.Name), benchmark.Status, benchmark.NsPerOp, benchmark.BytesPerOp, benchmark.AllocsPerOp)
		}
	}
	return output.String()
}

func markdownCell(value string) string {
	value = strings.ReplaceAll(value, "|", "\\|")
	return strings.ReplaceAll(value, "\n", " ")
}
