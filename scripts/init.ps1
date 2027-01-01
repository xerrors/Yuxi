param([switch]$ValidateSecurityEnv)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($args.Count) { throw 'Unknown initialization argument.' }
$options = if ($ValidateSecurityEnv) { '--validate-security-env' }
foreach ($name in 'python3', 'python', 'py') {
    $python = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$python -or $python.Source -like '*\Microsoft\WindowsApps\*') { continue }
    & $python.Source -I -S -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>$null
    if ($LASTEXITCODE -ne 0) { continue }
    & $python.Source -I -S -B -X utf8 (Join-Path $PSScriptRoot 'init.py') $options
    if ($LASTEXITCODE -ne 0) { throw 'Initialization failed.' }
    return
}
throw 'Initialization requires Python 3.9+ on the host.'
