#!/usr/bin/env bash
# test/ entry point.
#
# Stage 1 — regex-matches every script under test/ except this file itself
# (top level plus the ps1/ archive; generated directories are skipped) and
# syntax-validates each one:
#     *.py   py_compile
#     *.sh   bash -n plus a CRLF check (LF is mandated for shell scripts)
#     *.ps1  PowerShell language parser (archived PowerShell originals)
#
# Stage 2 — unless --validate-only, runs the strict Go suite through
# test/cmd/testrunner, the behavior of the former run.ps1 (which now lives in
# ps1/ as reference only).
#
# Usage: bash test/test.sh [--quick] [--validate-only]
#   --quick          pass -quick to the testrunner (skip race detector and
#                    active fuzzing)
#   --validate-only  stage 1 only

set -Eeuo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repository_root="$(cd -- "$here/.." && pwd)"

quick=false
validate_only=false

usage() {
	cat <<'USAGE'
Usage: bash test/test.sh [--quick] [--validate-only]

Stage 1 regex-matches every script under test/ except test.sh itself
(top level + ps1/ archive; node_modules, artifacts and reports skipped)
and syntax-validates it: *.py via py_compile, *.sh via bash -n plus a
CRLF check, *.ps1 via the PowerShell language parser.

Stage 2 runs the strict Go suite via test/cmd/testrunner (former run.ps1).

Options:
  --quick           pass -quick to the testrunner (faster local pass)
  --validate-only   stop after stage 1
  -h, --help        show this help
USAGE
}

while [ "$#" -gt 0 ]; do
	case "$1" in
	-q | --quick)
		quick=true
		;;
	--validate-only)
		validate_only=true
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		echo "unknown option: $1 (try --help)" >&2
		exit 2
		;;
	esac
	shift
done

tmpdir="$(mktemp -d "$here/.testsh.XXXXXXXXXX")"
trap 'rm -rf -- "$tmpdir"' EXIT

echo "== stage 1: script validation =="
echo "regex: \\.(py|sh|ps1)\$ under test/ (top level + ps1/), excluding test.sh itself"

mapfile -t scripts < <(
	find "$here" -maxdepth 2 -type f |
		grep -E '\.(py|sh|ps1)$' |
		grep -v -E '(/test\.sh$|/node_modules/|/artifacts/|/reports/|/\.testsh\.)' |
		sort
)

if [ "${#scripts[@]}" -eq 0 ]; then
	echo "ERROR: the script regex matched nothing; refusing to validate an empty set" >&2
	exit 2
fi
echo "matched ${#scripts[@]} script(s)"
echo

sh_files=()
py_files=()
ps1_files=()
for f in "${scripts[@]}"; do
	case "$f" in
	*.sh) sh_files+=("$f") ;;
	*.py) py_files+=("$f") ;;
	*.ps1) ps1_files+=("$f") ;;
	esac
done

checked=0
failed=0

pass_line() { printf 'PASS  %s\n' "$1"; }
fail_line() {
	printf 'FAIL  %s\n' "$1"
	failed=$((failed + 1))
}

# --- .sh: bash -n + CRLF check ---------------------------------------------
for f in "${sh_files[@]}"; do
	name="${f#"$here"/}"
	checked=$((checked + 1))
	syntax_ok=true
	if ! bash -n "$f" 2>"$tmpdir/shn.err"; then
		syntax_ok=false
	fi
	crlf_ok=true
	if LC_ALL=C grep -q $'\r' "$f" 2>/dev/null; then
		crlf_ok=false
	fi
	if $syntax_ok && $crlf_ok; then
		pass_line "$name"
	else
		reason=""
		$syntax_ok || reason="bash -n reported a syntax error"
		$crlf_ok || reason="${reason:+$reason; }contains CRLF line endings (LF is mandated)"
		fail_line "$name  [$reason]"
		sed 's/^/        /' "$tmpdir/shn.err" 2>/dev/null || true
	fi
done

# --- .py: py_compile --------------------------------------------------------
py_cmd=()
if [ "${#py_files[@]}" -gt 0 ]; then
	for cand in python3 python; do
		if command -v "$cand" >/dev/null 2>&1 &&
			"$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
			py_cmd=("$cand")
			break
		fi
	done
	if [ "${#py_cmd[@]}" -eq 0 ] && command -v py >/dev/null 2>&1 &&
		py -3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
		py_cmd=(py -3)
	fi
	if [ "${#py_cmd[@]}" -eq 0 ]; then
		echo "ERROR: Python >= 3.8 not found; cannot validate ${#py_files[@]} .py file(s)" >&2
		exit 2
	fi
	to_win_path() {
		if command -v cygpath >/dev/null 2>&1; then cygpath -w -- "$1"; else printf '%s' "$1"; fi
	}
	for f in "${py_files[@]}"; do
		name="${f#"$here"/}"
		checked=$((checked + 1))
		if "${py_cmd[@]}" -c 'import sys; compile(open(sys.argv[1], "rb").read(), sys.argv[1], "exec")' \
			"$(to_win_path "$f")" 2>"$tmpdir/pyc.err"; then
			pass_line "$name"
		else
			fail_line "$name"
			sed 's/^/        /' "$tmpdir/pyc.err" 2>/dev/null | tail -5 || true
		fi
	done
fi

# --- .ps1: PowerShell language parser (batched, relative paths) -------------
if [ "${#ps1_files[@]}" -gt 0 ]; then
	if command -v pwsh >/dev/null 2>&1; then
		ps_exe=pwsh
	elif command -v powershell >/dev/null 2>&1; then
		ps_exe=powershell
	else
		echo "ERROR: neither pwsh nor powershell found; cannot validate ${#ps1_files[@]} .ps1 file(s)" >&2
		exit 2
	fi
	cat >"$tmpdir/validate.ps1" <<'PS1'
param([string]$ListPath)
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}
$files = Get-Content -LiteralPath $ListPath -Encoding UTF8 | Where-Object { $_ -and $_.Trim().Length -gt 0 }
foreach ($f in $files) {
	if (-not (Test-Path -LiteralPath $f)) {
		Write-Output ("FAIL`t{0}`tfile not found" -f $f)
		continue
	}
	$tokens = $null
	$errors = $null
	$full = (Resolve-Path -LiteralPath $f).Path
	[System.Management.Automation.Language.Parser]::ParseFile($full, [ref]$tokens, [ref]$errors) | Out-Null
	if ($errors -and $errors.Count -gt 0) {
		$details = ($errors | ForEach-Object { 'line {0}: {1}' -f $_.Extent.StartLineNumber, $_.Message }) -join ' | '
		Write-Output ("FAIL`t{0}`t{1}" -f $f, $details)
	}
	else {
		Write-Output ("PASS`t{0}" -f $f)
	}
}
PS1
	: >"$tmpdir/ps1list.txt"
	for f in "${ps1_files[@]}"; do
		printf '%s\n' "${f#"$here"/}" >>"$tmpdir/ps1list.txt"
	done
	if (cd "$here" && "$ps_exe" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass \
		-File "$tmpdir/validate.ps1" -List "$tmpdir/ps1list.txt") >"$tmpdir/ps1.out" 2>"$tmpdir/ps1.err"; then
		:
	else
		echo "ERROR: PowerShell validator itself failed:" >&2
		sed 's/^/        /' "$tmpdir/ps1.err" >&2 || true
		exit 2
	fi
	while IFS= read -r line; do
		[ -z "$line" ] && continue
		status="${line%%$'\t'*}"
		rest="${line#*$'\t'}"
		rel="${rest%%$'\t'*}"
		checked=$((checked + 1))
		if [ "$status" = "PASS" ]; then
			pass_line "$rel"
		else
			detail="${rest#*$'\t'}"
			fail_line "$rel"
			printf '        %s\n' "$detail"
		fi
	done <"$tmpdir/ps1.out"
fi

echo
echo "== validation summary: $checked checked, $failed failed =="
echo
if [ "$failed" -gt 0 ]; then
	exit 1
fi
if $validate_only; then
	echo "validation-only run: Go suite skipped"
	exit 0
fi

# --- stage 2: Go strict suite (the former run.ps1) --------------------------
echo "== stage 2: Go strict suite (test/cmd/testrunner) =="

is_wsl=false
if grep -qi microsoft /proc/version 2>/dev/null; then
	is_wsl=true
fi

to_win_path() {
	if command -v cygpath >/dev/null 2>&1; then cygpath -w -- "$1"; else printf '%s' "$1"; fi
}

go_exe=""
if [ -n "${BESZEL_TEST_GO:-}" ] && [ -x "$BESZEL_TEST_GO" ]; then
	go_exe="$BESZEL_TEST_GO"
elif [ "$is_wsl" != true ] && [ -x "/d/Development/Toolchains/Go/1.27.0/bin/go.exe" ]; then
	go_exe="/d/Development/Toolchains/Go/1.27.0/bin/go.exe"
elif [ "$is_wsl" != true ] && [ -x "/mnt/d/Development/Toolchains/Go/1.27.0/bin/go.exe" ]; then
	go_exe="/mnt/d/Development/Toolchains/Go/1.27.0/bin/go.exe"
elif command -v go >/dev/null 2>&1; then
	go_exe="$(command -v go)"
elif [ -x "$HOME/.cache/beszel-wsl-build/toolchains/go-1.27.0/bin/go" ]; then
	go_exe="$HOME/.cache/beszel-wsl-build/toolchains/go-1.27.0/bin/go"
fi
if [ -z "$go_exe" ]; then
	echo "ERROR: go toolchain not found (set BESZEL_TEST_GO to override)" >&2
	exit 2
fi
echo "go:     $go_exe"

go_cache_dir="$repository_root/test/artifacts/.go-build-cache"
mkdir -p "$go_cache_dir"

runner_args=(run ./test/cmd/testrunner -go "$(to_win_path "$go_exe")")
if bun_path="$(command -v bun || true)" && [ -n "$bun_path" ]; then
	runner_args+=(-bun "$(to_win_path "$bun_path")")
	echo "bun:    $bun_path"
fi
if $quick; then
	runner_args+=(-quick)
	echo "mode:   quick (race detector and active fuzzing skipped)"
fi

set +e
(
	cd "$repository_root" &&
		GOEXPERIMENT=nojsonv2 GOCACHE="$(to_win_path "$go_cache_dir")" "$go_exe" "${runner_args[@]}"
)
rc=$?
set -e
exit $rc
