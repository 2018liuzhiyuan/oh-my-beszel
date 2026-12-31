package main

import (
	"path/filepath"
	"time"
)

type stageDefinition struct {
	name        string
	subject     string
	parser      parserKind
	timeout     time.Duration
	arguments   []string
	environment []string
}

type buildTarget struct {
	name        string
	packagePath string
	filename    string
	environment []string
}

func suiteCommands(opts options, artifactsDirectory string) []commandSpec {
	coveragePath := filepath.Join(artifactsDirectory, "coverage.out")
	commands := []commandSpec{
		goCommand(opts, stageDefinition{
			name: "go-compile", subject: "go-packages", parser: parserGoTest, timeout: 5 * time.Minute,
			arguments: []string{"test", "-json", "-run=^$", "-count=1", "-tags=testing", "./..."},
		}),
		goCommand(opts, stageDefinition{
			name: "go-vet", subject: "go-packages", timeout: 5 * time.Minute,
			arguments: []string{"vet", "-tags=testing", "./..."},
		}),
		goCommand(opts, stageDefinition{
			name: "go-test", subject: "go-packages", parser: parserGoTest, timeout: 12 * time.Minute,
			arguments: []string{
				"test", "-json", "-shuffle=on", "-count=1", "-tags=testing",
				"-covermode=atomic", "-coverprofile=" + coveragePath, "./...",
			},
		}),
		goCommand(opts, stageDefinition{
			name: "go-coverage", subject: "go-packages", timeout: 2 * time.Minute,
			arguments: []string{"tool", "cover", "-func=" + coveragePath},
		}),
	}

	if !opts.quick {
		commands = append(commands,
			goCommand(opts, stageDefinition{
				name: "go-race", subject: "go-packages", parser: parserGoTest, timeout: 15 * time.Minute,
				arguments: []string{
					"test", "-json", "-race", "-shuffle=on", "-count=1",
					"-tags=testing", "-timeout=12m", "./...",
				},
			}),
			goCommand(opts, stageDefinition{
				name: "fuzz-smart-parser", subject: "test/contracts", parser: parserGoTest, timeout: 2 * time.Minute,
				arguments: []string{
					"test", "-json", "-run=^$", "-fuzz=FuzzSmartRawValueParser_never_panics",
					"-fuzztime=5s", "./test/contracts",
				},
			}),
			goCommand(opts, stageDefinition{
				name: "fuzz-system-json", subject: "test/contracts", parser: parserGoTest, timeout: 2 * time.Minute,
				arguments: []string{
					"test", "-json", "-run=^$", "-fuzz=FuzzSystemStatsJSONRoundTrip",
					"-fuzztime=5s", "./test/contracts",
				},
			}),
			goCommand(opts, stageDefinition{
				name: "fuzz-local-port-assignment", subject: "internal/hub", parser: parserGoTest, timeout: 2 * time.Minute,
				arguments: []string{
					"test", "-json", "-tags=testing", "-run=^$", "-fuzz=^FuzzParseLocalPortAssignment$",
					"-fuzztime=5s", "./internal/hub",
				},
			}),
		)
	}

	commands = append(commands,
		goCommand(opts, stageDefinition{
			name: "go-performance", subject: "test/performance", parser: parserBenchmark, timeout: 5 * time.Minute,
			arguments: []string{"test", "-run=^$", "-bench=^Benchmark", "-benchmem", "-count=5", "./test/performance"},
		}),
		buildCommand(opts, artifactsDirectory, buildTarget{name: "build-hub", packagePath: "internal/cmd/hub", filename: "beszel.exe"}),
		buildCommand(opts, artifactsDirectory, buildTarget{name: "build-agent", packagePath: "internal/cmd/agent", filename: "beszel-agent.exe"}),
		buildCommand(opts, artifactsDirectory, buildTarget{name: "build-monitor", packagePath: "internal/cmd/monitor", filename: "monitor.exe"}),
		buildCommand(opts, artifactsDirectory, buildTarget{
			name: "build-linux-hub", packagePath: "internal/cmd/hub", filename: "beszel-linux-amd64",
			environment: []string{"GOOS=linux", "GOARCH=amd64", "CGO_ENABLED=0"},
		}),
		buildCommand(opts, artifactsDirectory, buildTarget{
			name: "build-linux-agent", packagePath: "internal/cmd/agent", filename: "beszel-agent-linux-amd64",
			environment: []string{"GOOS=linux", "GOARCH=amd64", "CGO_ENABLED=0"},
		}),
		buildCommand(opts, artifactsDirectory, buildTarget{
			name: "build-freebsd-agent", packagePath: "internal/cmd/agent", filename: "beszel-agent-freebsd-amd64",
			environment: []string{"GOOS=freebsd", "GOARCH=amd64", "CGO_ENABLED=0"},
		}),
		buildCommand(opts, artifactsDirectory, buildTarget{
			name: "build-darwin-agent", packagePath: "internal/cmd/agent", filename: "beszel-agent-darwin-amd64",
			environment: []string{"GOOS=darwin", "GOARCH=amd64", "CGO_ENABLED=0"},
		}),
		bunCommand(opts, stageDefinition{
			name: "frontend-unit", subject: "frontend", parser: parserDiagnostics, timeout: 4 * time.Minute,
			arguments: []string{"test", "--bail=1"},
		}),
		bunCommand(opts, stageDefinition{
			name: "frontend-typecheck", subject: "frontend", parser: parserDiagnostics, timeout: 4 * time.Minute,
			arguments: []string{"x", "tsc", "--build"},
		}),
		bunCommand(opts, stageDefinition{
			name: "frontend-lint", subject: "frontend", parser: parserDiagnostics, timeout: 4 * time.Minute,
			arguments: []string{
				"x", "biome", "lint", "src", "vite.config.ts", "--error-on-warnings", "--max-diagnostics=200",
			},
		}),
		bunCommand(opts, stageDefinition{
			name: "frontend-build", subject: "frontend", timeout: 8 * time.Minute,
			arguments: []string{"run", "build"},
		}),
	)
	return commands
}

func goCommand(opts options, definition stageDefinition) commandSpec {
	return commandSpec{
		Name: definition.name, Subject: definition.subject, Executable: opts.goExecutable,
		Arguments: definition.arguments, Environment: definition.environment,
		WorkingDirectory: opts.root, Timeout: definition.timeout,
		Parser: definition.parser,
	}
}

func buildCommand(opts options, artifactsDirectory string, target buildTarget) commandSpec {
	output := filepath.Join(artifactsDirectory, target.filename)
	return goCommand(opts, stageDefinition{
		name: target.name, subject: target.packagePath, timeout: 8 * time.Minute,
		environment: target.environment,
		arguments: []string{
			"build", "-trimpath", "-o", output, "-ldflags", "-w -s", "./" + target.packagePath,
		},
	})
}

func bunCommand(opts options, definition stageDefinition) commandSpec {
	return commandSpec{
		Name: definition.name, Subject: definition.subject, Executable: opts.bunExecutable,
		Arguments: definition.arguments, WorkingDirectory: filepath.Join(opts.root, "internal", "site"),
		Timeout: definition.timeout, Parser: definition.parser,
	}
}
