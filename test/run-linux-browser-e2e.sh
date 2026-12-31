#!/usr/bin/env bash

set -Eeuo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repository_root="$(cd -- "$script_dir/.." && pwd)"
run_id="${BESZEL_E2E_RUN_ID:-linux-browser-$(date -u +%Y%m%d-%H%M%S)}"
output_dir="${BESZEL_E2E_OUTPUT_DIR:-$repository_root/test/artifacts/$run_id}"
hub_binary="$repository_root/build/linux/beszel"
bind_host="${BESZEL_E2E_BIND_HOST:-127.0.0.1}"
public_host="${BESZEL_E2E_PUBLIC_HOST:-127.0.0.1}"
tool_cache="${BESZEL_WSL_TOOL_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/beszel-wsl-build/toolchains}"
bun_binary="$tool_cache/bun-1.4.0/bin/bun"
data_dir=""
hub_pid=""
browser_package_dir=""
browser_font_package_dir=""

die() {
	printf 'ERROR: %s\n' "$*" >&2
	exit 1
}

cleanup() {
	if [[ -n "$hub_pid" ]]; then
		kill "$hub_pid" >/dev/null 2>&1 || true
		wait "$hub_pid" >/dev/null 2>&1 || true
	fi
	if [[ -n "$data_dir" && -d "$data_dir" && "$data_dir" == "${TMPDIR:-/tmp}/beszel-linux-browser."* ]]; then
		rm -rf -- "$data_dir"
	fi
	if [[ -n "$browser_package_dir" && -d "$browser_package_dir" && "$browser_package_dir" == "${TMPDIR:-/tmp}/beszel-browser-libs."* ]]; then
		rm -rf -- "$browser_package_dir"
	fi
	if [[ -n "$browser_font_package_dir" && -d "$browser_font_package_dir" && "$browser_font_package_dir" == "${TMPDIR:-/tmp}/beszel-browser-fonts."* ]]; then
		rm -rf -- "$browser_font_package_dir"
	fi
}

bootstrap_browser_fonts() {
	local distribution_id
	local architecture
	local font_root
	local font_directory
	local fontconfig_file

	distribution_id="$(. /etc/os-release && printf '%s' "$ID")"
	architecture="$(dpkg --print-architecture)"
	font_root="$tool_cache/browser-fonts-$distribution_id-$architecture"
	font_directory="$font_root/usr/share/fonts"
	if ! find "$font_directory" -type f \( -name '*.ttf' -o -name '*.ttc' \) -print -quit 2>/dev/null | grep -q .; then
		printf 'Preparing user-space CJK browser fonts (no sudo required)\n'
		browser_font_package_dir="$(mktemp -d "${TMPDIR:-/tmp}/beszel-browser-fonts.XXXXXX")"
		(
			cd -- "$browser_font_package_dir"
			env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy apt-get download fonts-wqy-zenhei
		)
		mkdir -p -- "$font_root"
		for package in "$browser_font_package_dir"/*.deb; do
			dpkg-deb -x "$package" "$font_root"
			dpkg-deb --field "$package" Package Version >> "$output_dir/browser-font-packages.txt"
		done
	fi

	fontconfig_file="$output_dir/fontconfig.xml"
	{
		printf '<?xml version="1.0"?>\n'
		printf '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
		printf '<fontconfig>\n'
		printf '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\n'
		printf '  <dir>%s</dir>\n' "$font_directory"
		printf '</fontconfig>\n'
	} > "$fontconfig_file"
	export FONTCONFIG_FILE="$fontconfig_file"
	fc-match -f '%{family}\n%{lang}\n' ':lang=zh-cn' > "$output_dir/cjk-font-match.txt"
	grep -Eqi '(^|\|)zh-cn(\||$)' "$output_dir/cjk-font-match.txt" || die "fontconfig did not select a font supporting Simplified Chinese"
}
trap cleanup EXIT

bootstrap_browser_libraries() {
	local browser_executable
	local distribution_id
	local architecture
	local multiarch
	local library_root
	local library_dir
	local missing_libraries

	browser_executable="$(find "$HOME/.cache/ms-playwright" -type f -path '*/chrome-linux64/chrome' | sort | tail -n 1)"
	[[ -x "$browser_executable" ]] || die "installed Linux Chromium executable was not found"
	distribution_id="$(. /etc/os-release && printf '%s' "$ID")"
	architecture="$(dpkg --print-architecture)"
	case "$architecture" in
		amd64) multiarch="x86_64-linux-gnu" ;;
		arm64) multiarch="aarch64-linux-gnu" ;;
		*) die "unsupported Ubuntu package architecture for Chromium libraries: $architecture" ;;
	esac
	library_root="$tool_cache/browser-libs-$distribution_id-$architecture"
	library_dir="$library_root/usr/lib/$multiarch"

	if [[ -d "$library_dir" ]]; then
		export LD_LIBRARY_PATH="$library_dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
	fi
	missing_libraries="$(ldd "$browser_executable" | awk '/not found/ { print $1 }')"
	[[ -n "$missing_libraries" ]] || return 0

	printf 'Preparing user-space Chromium libraries (no sudo required): %s\n' "$missing_libraries"
	browser_package_dir="$(mktemp -d "${TMPDIR:-/tmp}/beszel-browser-libs.XXXXXX")"
	(
		cd -- "$browser_package_dir"
		env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
			apt-get download libnspr4 libnss3 libasound2t64 libasound2-data \
			libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0t64 libpango-1.0-0 libxfixes3 \
			libfribidi0 libharfbuzz0b libthai0 libdatrie1 libgraphite2-3
	)
	mkdir -p -- "$library_root"
	for package in "$browser_package_dir"/*.deb; do
		dpkg-deb -x "$package" "$library_root"
		dpkg-deb --field "$package" Package Version >> "$output_dir/browser-packages.txt"
	done
	export LD_LIBRARY_PATH="$library_dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
	missing_libraries="$(ldd "$browser_executable" | awk '/not found/ { print $1 }')"
	[[ -z "$missing_libraries" ]] || die "Linux Chromium libraries are still missing: $missing_libraries"
}

[[ -x "$hub_binary" ]] || die "Linux Hub not found at $hub_binary; run test/build-wsl.sh first"
if [[ ! -x "$bun_binary" ]]; then
	bun_binary="$(command -v bun || true)"
fi
[[ -x "$bun_binary" ]] || die "Bun not found; run test/build-wsl.sh first"
if [[ -x "$tool_cache/node-22.23.2/bin/node" ]]; then
	export PATH="$tool_cache/node-22.23.2/bin:$PATH"
fi
command -v node >/dev/null 2>&1 || die "Node.js not found; run test/build-wsl.sh first"

mkdir -p -- "$output_dir/screenshots"
data_dir="$(mktemp -d "${TMPDIR:-/tmp}/beszel-linux-browser.XXXXXX")"
port="${BESZEL_E2E_PORT:-$(python3 -c 'import socket; sock = socket.socket(); sock.bind(("127.0.0.1", 0)); print(sock.getsockname()[1]); sock.close()')}"
base_url="http://$public_host:$port"
health_url="http://127.0.0.1:$port"

ssh-keygen -q -t ed25519 -N "" -f "$data_dir/id_ed25519"
cp -- "$data_dir/id_ed25519.pub" "$output_dir/agent-public-key.txt"

{
	printf 'run_id=%s\n' "$run_id"
	printf 'utc_started=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	printf 'kernel=%s\n' "$(uname -srmo)"
	printf 'distribution=%s\n' "$(. /etc/os-release && printf '%s' "$PRETTY_NAME")"
	printf 'hub=%s\n' "$hub_binary"
	printf 'bun=%s\n' "$($bun_binary --version)"
	printf 'base_url=%s\n' "$base_url"
	printf 'bind_host=%s\n' "$bind_host"
	printf 'public_host=%s\n' "$public_host"
} > "$output_dir/environment.txt"

printf 'Starting Linux Hub at %s\n' "$base_url"
"$hub_binary" --dir "$data_dir" serve --http "$bind_host:$port" > "$output_dir/hub.log" 2>&1 &
hub_pid="$!"

ready=0
for _ in $(seq 1 120); do
	if curl --fail --silent --show-error "$health_url/api/health" >/dev/null 2>&1; then
		ready=1
		break
	fi
	if ! kill -0 "$hub_pid" >/dev/null 2>&1; then
		die "Linux Hub exited before becoming healthy; see $output_dir/hub.log"
	fi
	sleep 0.25
done
[[ "$ready" == "1" ]] || die "Linux Hub did not become healthy within 30 seconds"

cd -- "$script_dir/e2e"
printf 'Installing pinned Playwright test dependencies\n'
"$bun_binary" install --frozen-lockfile
if [[ "${BESZEL_E2E_INSTALL_BROWSER:-1}" == "1" ]]; then
	printf 'Ensuring Linux Chromium is installed\n'
	if [[ -n "${BESZEL_E2E_BROWSER_PROXY:-}" ]]; then
		HTTP_PROXY="$BESZEL_E2E_BROWSER_PROXY" HTTPS_PROXY="$BESZEL_E2E_BROWSER_PROXY" \
			http_proxy="$BESZEL_E2E_BROWSER_PROXY" https_proxy="$BESZEL_E2E_BROWSER_PROXY" \
			"$bun_binary" x playwright install chromium --no-shell
	elif ! env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
		"$bun_binary" x playwright install chromium --no-shell; then
		printf 'Direct Chromium download failed; retrying with the configured proxy\n'
		"$bun_binary" x playwright install chromium --no-shell
	fi
fi
bootstrap_browser_libraries
bootstrap_browser_fonts

printf 'Running Linux Chromium interaction stress suite\n'
BESZEL_E2E_BASE_URL="$base_url" \
BESZEL_E2E_EMAIL="browser-e2e@example.com" \
BESZEL_E2E_PASSWORD="Beszel-E2E-2026!" \
BESZEL_E2E_OUTPUT_DIR="$output_dir" \
BESZEL_E2E_SYSTEM_NAME="${BESZEL_E2E_SYSTEM_NAME:-gpu-node-a}" \
	"$bun_binary" x playwright test --config playwright.config.ts "$@" 2>&1 | tee "$output_dir/browser.log"

{
	printf 'status=PASS\n'
	printf 'utc_finished=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	printf 'screenshots=%s\n' "$(find "$output_dir/screenshots" -maxdepth 1 -type f -name '*.png' | wc -l)"
	printf 'live_system=%s\n' "${BESZEL_E2E_SYSTEM_NAME:-not-configured}"
} > "$output_dir/result.txt"

printf 'Linux browser E2E passed. Evidence: %s\n' "$output_dir"
