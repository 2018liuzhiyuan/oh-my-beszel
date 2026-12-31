package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
)

type reportPaths struct {
	json     string
	markdown string
}

type lastRun struct {
	Status         Status `json:"status"`
	JSONReport     string `json:"jsonReport"`
	MarkdownReport string `json:"markdownReport"`
}

func writeLatestPointers(root string, report Report, paths reportPaths) error {
	reportsDirectory := filepath.Join(root, "test", "reports")
	if err := copyFile(paths.json, filepath.Join(reportsDirectory, "latest.json")); err != nil {
		return err
	}
	if err := copyFile(paths.markdown, filepath.Join(reportsDirectory, "latest.md")); err != nil {
		return err
	}
	state := lastRun{
		Status: report.Status, JSONReport: paths.json, MarkdownReport: paths.markdown,
	}
	contents, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return fmt.Errorf("encode last-run state: %w", err)
	}
	contents = append(contents, '\n')
	if err := os.WriteFile(filepath.Join(root, "test", ".last-run.json"), contents, 0o644); err != nil {
		return fmt.Errorf("write last-run state: %w", err)
	}
	return nil
}

func copyFile(source, destination string) error {
	sourceFile, err := os.Open(source)
	if err != nil {
		return fmt.Errorf("open report source: %w", err)
	}
	defer sourceFile.Close()
	destinationFile, err := os.Create(destination)
	if err != nil {
		return fmt.Errorf("create latest report: %w", err)
	}
	defer destinationFile.Close()
	if _, err := io.Copy(destinationFile, sourceFile); err != nil {
		return fmt.Errorf("copy latest report: %w", err)
	}
	return nil
}
