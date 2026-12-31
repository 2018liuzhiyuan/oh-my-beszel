#Requires -Version 7.0
[CmdletBinding()]
param(
 [ValidateRange(1, 50)]
 [int]$RepeatEach = 1,
 [switch]$SkipBuild,
 [switch]$InstallBrowser
)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'run-readme-screenshots.ps1') -Spec 'logout-latency.spec.ts' -RepeatEach $RepeatEach -SkipBuild:$SkipBuild -InstallBrowser:$InstallBrowser
