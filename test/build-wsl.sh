#!/usr/bin/env bash

set -Eeuo pipefail

readonly REQUIRED_GO_VERSION="1.26.1"
readonly BOOTSTRAP_GO_VERSION="1.27.0"
readonly BOOTSTRAP_GO_SHA256="675c26c449cbb18fc24b74650de1eabbae6e16f64326fd85a283fb3b58280685"
readonly BOOTSTRAP_BUN_VERSION="1.4.0"
readonly BOOTSTRAP_BUN_SHA256="2d03fb5fb83ac8b567aca0a281b2ce1a1a19d488f56c2968d88c3f25e92fe452"
readonly REQUIRED_NODE_VERSION="22.12.0"
readonly BOOTSTRAP_NODE_VERSION="22.23.2"
readonly BOOTSTRAP_NODE_SHA256="d60acfe00a2932254bb0ad20e01b0d74397a0875595de719654b214f4b03f307"

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repository_root="$(cd -- "$script_dir/.." && pwd)"
artifact_root="${BESZEL_WSL_ARTIFACT_ROOT:-$repository_root/test/artifacts}"
run_id="${BESZEL_WSL_RUN_ID:-wsl-$(date -u +%Y%m%d-%H%M%S)}"
artifact_dir="$artifact_root/$run_id"
publish_dir="$repository_root/build/linux"
tool_cache="${BESZEL_WSL_TOOL_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/beszel-wsl-build/toolchains}"
bootstrap_tools="${BESZEL_WSL_BOOTSTRAP:-1}"
scratch_dir=""

die() {
	printf 'ERROR: %s\n' "$*" >&2
	exit 1
}

cleanup() {
	if [[ -n "$scratch_dir" && -d "$scratch_dir" && "$scratch_dir" == "${TMPDIR:-/tmp}/beszel-wsl-build."* ]]; then
		rm -rf -- "$scratch_dir"
	fi
}
trap cleanup EXIT

require_command() {
	command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

version_at_least() {
	local actual="$1"
	local required="$2"
	[[ "$(printf '%s\n%s\n' "$required" "$actual" | sort -V | head -n 1)" == "$required" ]]
}

configure_proxy() {
	local proxy="${BESZEL_WSL_PROXY:-}"
	local gateway

	[[ -n "$proxy" ]] || return 0
	if [[ "$proxy" =~ ^(https?://)(127\.0\.0\.1|localhost)(:[0-9]+.*)$ ]]; then
		gateway="$(ip route | sed -n 's/^default via \([^ ]*\).*/\1/p' | head -n 1)"
		[[ -n "$gateway" ]] || die "could not translate the Windows localhost proxy to the WSL gateway"
		proxy="${BASH_REMATCH[1]}${gateway}${BASH_REMATCH[3]}"
	fi

	export HTTP_PROXY="$proxy"
	export HTTPS_PROXY="$proxy"
	export http_proxy="$proxy"
	export https_proxy="$proxy"
	printf 'WSL proxy configured.\n'
}

download_verified() {
	local url="$1"
	local expected_sha256="$2"
	local destination="$3"

	curl --fail --location --silent --show-error \
		--retry 5 --retry-all-errors --connect-timeout 20 \
		--output "$destination" "$url"
	printf '%s  %s\n' "$expected_sha256" "$destination" | sha256sum --check --status \
		|| die "SHA-256 verification failed for $url"
}

bootstrap_go() {
	local install_root="$tool_cache/go-$BOOTSTRAP_GO_VERSION"
	local temp_root

	if [[ ! -x "$install_root/bin/go" ]]; then
		[[ "$bootstrap_tools" == "1" ]] || die "Go >= $REQUIRED_GO_VERSION is required (set BESZEL_WSL_BOOTSTRAP=1 to install a cached copy)"
		mkdir -p -- "$tool_cache"
		temp_root="$(mktemp -d "$tool_cache/go-download.XXXXXX")"
		download_verified \
			"https://go.dev/dl/go${BOOTSTRAP_GO_VERSION}.linux-amd64.tar.gz" \
			"$BOOTSTRAP_GO_SHA256" \
			"$temp_root/go.tar.gz"
		tar -xzf "$temp_root/go.tar.gz" -C "$temp_root"
		[[ -x "$temp_root/go/bin/go" ]] || die "downloaded Go archive did not contain bin/go"
		mv -- "$temp_root/go" "$install_root"
		rm -rf -- "$temp_root"
	fi
	export PATH="$install_root/bin:$PATH"
}

bootstrap_bun() {
	local install_root="$tool_cache/bun-$BOOTSTRAP_BUN_VERSION"
	local temp_root

	if [[ ! -x "$install_root/bin/bun" ]]; then
		[[ "$bootstrap_tools" == "1" ]] || die "Bun is required (set BESZEL_WSL_BOOTSTRAP=1 to install a cached copy)"
		require_command python3
		mkdir -p -- "$tool_cache"
		temp_root="$(mktemp -d "$tool_cache/bun-download.XXXXXX")"
		download_verified \
			"https://github.com/oven-sh/bun/releases/download/bun-v${BOOTSTRAP_BUN_VERSION}/bun-linux-x64.zip" \
			"$BOOTSTRAP_BUN_SHA256" \
			"$temp_root/bun.zip"
		python3 -m zipfile -e "$temp_root/bun.zip" "$temp_root/unpacked"
		[[ -f "$temp_root/unpacked/bun-linux-x64/bun" ]] || die "downloaded Bun archive did not contain the Linux x64 executable"
		mkdir -p -- "$install_root/bin"
		install -m 0755 "$temp_root/unpacked/bun-linux-x64/bun" "$install_root/bin/bun"
		rm -rf -- "$temp_root"
	fi
	export PATH="$install_root/bin:$PATH"
}

bootstrap_node() {
	local install_root="$tool_cache/node-$BOOTSTRAP_NODE_VERSION"
	local temp_root

	if [[ ! -x "$install_root/bin/node" ]]; then
		[[ "$bootstrap_tools" == "1" ]] || die "Node.js >= $REQUIRED_NODE_VERSION is required (set BESZEL_WSL_BOOTSTRAP=1 to install a cached copy)"
		mkdir -p -- "$tool_cache"
		temp_root="$(mktemp -d "$tool_cache/node-download.XXXXXX")"
		download_verified \
			"https://nodejs.org/dist/v${BOOTSTRAP_NODE_VERSION}/node-v${BOOTSTRAP_NODE_VERSION}-linux-x64.tar.xz" \
			"$BOOTSTRAP_NODE_SHA256" \
			"$temp_root/node.tar.xz"
		tar -xJf "$temp_root/node.tar.xz" -C "$temp_root"
		[[ -x "$temp_root/node-v${BOOTSTRAP_NODE_VERSION}-linux-x64/bin/node" ]] \
			|| die "downloaded Node.js archive did not contain bin/node"
		mv -- "$temp_root/node-v${BOOTSTRAP_NODE_VERSION}-linux-x64" "$install_root"
		rm -rf -- "$temp_root"
	fi
	export PATH="$install_root/bin:$PATH"
}

select_toolchains() {
	local installed_go_version=""
	local installed_node_version=""

	if command -v go >/dev/null 2>&1; then
		installed_go_version="$(go env GOVERSION | sed 's/^go//')"
	fi
	if [[ -z "$installed_go_version" ]] || ! version_at_least "$installed_go_version" "$REQUIRED_GO_VERSION"; then
		bootstrap_go
	fi
	command -v bun >/dev/null 2>&1 || bootstrap_bun
	if command -v node >/dev/null 2>&1; then
		installed_node_version="$(node --version | sed 's/^v//')"
	fi
	if [[ -z "$installed_node_version" ]] || ! version_at_least "$installed_node_version" "$REQUIRED_NODE_VERSION"; then
		bootstrap_node
	fi

	installed_go_version="$(go env GOVERSION | sed 's/^go//')"
	version_at_least "$installed_go_version" "$REQUIRED_GO_VERSION" \
		|| die "Go $installed_go_version is older than required Go $REQUIRED_GO_VERSION"
}

copy_worktree() {
	scratch_dir="$(mktemp -d "${TMPDIR:-/tmp}/beszel-wsl-build.XXXXXX")"
	tar -C "$repository_root" \
		--exclude='./.git' \
		--exclude='./.codegraph' \
		--exclude='./.omo' \
		--exclude='./.tmp' \
		--exclude='./beszel_data' \
		--exclude='./build' \
		--exclude='./internal/site/dist' \
		--exclude='./internal/site/node_modules' \
		--exclude='./test/.last-run.json' \
		--exclude='./test/artifacts' \
		--exclude='./test/reports' \
		-cf - . | tar -C "$scratch_dir" -xf -
}

run_stage() {
	local label="$1"
	shift
	printf '\n==> %s\n' "$label"
	"$@"
}

build_go_binary() {
	local output="$1"
	local package_path="$2"
	shift 2
	go build "$@" -buildvcs=false -trimpath -ldflags '-s -w' -o "$output" "$package_path"
}

mkdir -p -- "$artifact_dir/bin"
exec > >(tee "$artifact_dir/build.log") 2>&1

printf 'Beszel WSL build run: %s\n' "$run_id"
printf 'Repository: %s\n' "$repository_root"
printf 'Artifacts: %s\n' "$artifact_dir"

require_command curl
require_command file
require_command ip
require_command sha256sum
require_command sort
require_command tar
configure_proxy
select_toolchains
copy_worktree

export CGO_ENABLED=0
export GOEXPERIMENT=nojsonv2
export GOPROXY="${BESZEL_WSL_GOPROXY:-https://proxy.golang.org,direct}"
export GOTOOLCHAIN=local

go_arch="$(go env GOARCH)"
go_os="$(go env GOOS)"
[[ "$go_os" == "linux" ]] || die "the selected Go toolchain targets $go_os, not Linux"

{
	printf 'run_id=%s\n' "$run_id"
	printf 'utc_started=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	printf 'kernel=%s\n' "$(uname -srmo)"
	printf 'distribution=%s\n' "$(. /etc/os-release && printf '%s' "$PRETTY_NAME")"
	printf 'go=%s\n' "$(go version)"
	printf 'bun=%s\n' "$(bun --version)"
	printf 'node=%s\n' "$(node --version)"
	printf 'goos=%s\n' "$go_os"
	printf 'goarch=%s\n' "$go_arch"
} > "$artifact_dir/environment.txt"

cd -- "$scratch_dir"

run_stage "Frontend dependency install" bun install --cwd ./internal/site --frozen-lockfile
run_stage "Frontend production build" bun run --cwd ./internal/site build
run_stage "Frontend tests" bash -c 'cd internal/site && bun test'
run_stage "Frontend TypeScript build check" bash -c 'cd internal/site && bun x tsc --build'
run_stage "Frontend Biome lint" bash -c 'cd internal/site && bun x biome lint src vite.config.ts --error-on-warnings --max-diagnostics=200'

run_stage "Go tests" go test -tags=testing ./...
run_stage "Go vet" go vet -tags=testing ./...

run_stage "Linux Hub build" \
	build_go_binary "$artifact_dir/bin/beszel-linux-$go_arch" ./internal/cmd/hub
run_stage "Linux Agent build (generic)" \
	build_go_binary "$artifact_dir/bin/beszel-agent-linux-$go_arch" ./internal/cmd/agent
run_stage "Linux Agent build (glibc/NVML)" \
	build_go_binary "$artifact_dir/bin/beszel-agent-linux-${go_arch}-glibc" ./internal/cmd/agent -tags glibc

run_stage "Windows Hub cross-build" env GOOS=windows GOARCH=amd64 \
	go build -buildvcs=false -trimpath -ldflags '-s -w' -o "$artifact_dir/bin/beszel-windows-amd64.exe" ./internal/cmd/hub
run_stage "Windows Agent cross-build" env GOOS=windows GOARCH=amd64 \
	go build -buildvcs=false -trimpath -ldflags '-s -w' -o "$artifact_dir/bin/beszel-agent-windows-amd64.exe" ./internal/cmd/agent
run_stage "Windows Monitor cross-build" env GOOS=windows GOARCH=amd64 \
	go build -buildvcs=false -trimpath -ldflags '-s -w -H windowsgui' -o "$artifact_dir/bin/Monitor-windows-amd64.exe" ./internal/cmd/monitor

run_stage "Linux Hub smoke test" "$artifact_dir/bin/beszel-linux-$go_arch" --help
run_stage "Linux Agent smoke test" "$artifact_dir/bin/beszel-agent-linux-$go_arch" --help

for binary in "$artifact_dir"/bin/*; do
	[[ -s "$binary" ]] || die "empty build artifact: $binary"
	file "$binary"
done
(cd "$artifact_dir" && sha256sum bin/* > sha256sums.txt)

run_stage "Publish stable Linux build" mkdir -p -- "$publish_dir"
install -m 0755 "$artifact_dir/bin/beszel-linux-$go_arch" "$publish_dir/beszel"
install -m 0755 "$artifact_dir/bin/beszel-agent-linux-$go_arch" "$publish_dir/beszel-agent"
install -m 0755 "$artifact_dir/bin/beszel-agent-linux-${go_arch}-glibc" "$publish_dir/beszel-agent-glibc"
(cd "$publish_dir" && sha256sum beszel beszel-agent beszel-agent-glibc > sha256sums.txt)
{
	printf 'run_id=%s\n' "$run_id"
	printf 'built_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	printf 'distribution=%s\n' "$(. /etc/os-release && printf '%s' "$PRETTY_NAME")"
	printf 'go=%s\n' "$(go version)"
	printf 'bun=%s\n' "$(bun --version)"
	printf 'goos=%s\n' "$go_os"
	printf 'goarch=%s\n' "$go_arch"
} > "$publish_dir/build-info.txt"
{
	printf 'Beszel Linux build\n\n'
	printf 'Hub:                  ./beszel serve --http 127.0.0.1:8090\n'
	printf 'Agent (generic):      ./beszel-agent\n'
	printf 'Agent (glibc / NVML): ./beszel-agent-glibc\n\n'
	printf 'Verify: sha256sum --check sha256sums.txt\n'
} > "$publish_dir/README.txt"

{
	printf 'status=PASS\n'
	printf 'utc_finished=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	printf 'artifact_count=%s\n' "$(find "$artifact_dir/bin" -maxdepth 1 -type f | wc -l)"
} > "$artifact_dir/result.txt"

printf '\nWSL compatibility build passed.\n'
printf 'Artifacts and logs: %s\n' "$artifact_dir"
printf 'Stable Linux build: %s\n' "$publish_dir"
