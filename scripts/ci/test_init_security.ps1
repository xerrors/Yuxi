# Native PowerShell negative controls for scripts/init.ps1 security validation.

param([switch]$Isolated)

$ErrorActionPreference = "Stop"
if (Test-Path Variable:PSNativeCommandUseErrorActionPreference) {
    $PSNativeCommandUseErrorActionPreference = $false
}
$PowerShellPath = (Get-Process -Id $PID).Path
$toolEnvironment = @(
    "PATH", "HOME", "TMPDIR", "TEMP", "TMP", "USERPROFILE", "SystemRoot", "SystemDrive", "ProgramData",
    "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT"
)
if (!$Isolated) {
    # 只给子进程传递工具与系统设置。调用者的业务配置不进入测试，也无需备份和恢复。
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $PowerShellPath
    $start.WorkingDirectory = [IO.Path]::GetTempPath()
    $start.UseShellExecute = $false
    foreach ($argument in @("-NoProfile", "-NonInteractive", "-File", $PSCommandPath, "-Isolated")) {
        $start.ArgumentList.Add($argument)
    }
    $start.Environment.Clear()
    foreach ($name in $toolEnvironment) {
        $value = [Environment]::GetEnvironmentVariable($name)
        if ($value) { $start.Environment[$name] = $value }
    }
    $process = [Diagnostics.Process]::Start($start)
    try {
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw "PowerShell initialization tests failed." }
    } finally {
        $process.Dispose()
    }
    return
}

# PowerShell 与 macOS 可能补入这两个系统变量。进入任何用例前拒绝继承其他设置。
$allowed = $toolEnvironment + @("PSModulePath", "__CF_USER_TEXT_ENCODING")
if (Get-ChildItem Env: -Name | Where-Object { $_ -notin $allowed }) {
    throw "PowerShell initialization tests require an isolated environment."
}
$InitScript = (Resolve-Path (Join-Path $PSScriptRoot "../init.ps1")).Path

function Invoke-SecurityValidation([string]$EnvContent) {
    $caseDirectory = Join-Path ([IO.Path]::GetTempPath()) ("yuxi-init-security-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $caseDirectory | Out-Null
    try {
        Set-Content -Path (Join-Path $caseDirectory ".env") -Value $EnvContent -Encoding utf8NoBOM
        Push-Location $caseDirectory
        try {
            & $PowerShellPath -NoProfile -NonInteractive -File $InitScript -ValidateSecurityEnv *> $null
            return $LASTEXITCODE
        } finally {
            Pop-Location
        }
    } finally {
        Remove-Item -LiteralPath $caseDirectory -Recurse -Force
    }
}

function Assert-SecurityValidation([string]$Name, [string]$EnvContent, [bool]$ShouldPass) {
    $exitCode = Invoke-SecurityValidation $EnvContent
    if ($ShouldPass -and $exitCode -ne 0) {
        throw "$Name should pass security validation but exited with $exitCode"
    }
    if (-not $ShouldPass -and $exitCode -eq 0) {
        throw "$Name should fail security validation"
    }
}

function New-SecurityEnv([string]$JwtSecret, [string]$ApiSecret) {
    return @(
        "JWT_SECRET_KEY=$JwtSecret",
        "API_KEY_DERIVATION_SECRET=$ApiSecret"
    ) -join [Environment]::NewLine
}

$validJwt = "jwt-secret-value-that-is-at-least-32-characters"
$validApi = "api-secret-value-that-is-at-least-32-characters"

Assert-SecurityValidation "valid distinct secrets" (New-SecurityEnv $validJwt $validApi) $true
Assert-SecurityValidation "short JWT secret" (New-SecurityEnv "short" $validApi) $false
Assert-SecurityValidation "reused API derivation secret" (New-SecurityEnv $validJwt $validJwt) $false
Assert-SecurityValidation "leading whitespace" (New-SecurityEnv " $validJwt" $validApi) $false
Assert-SecurityValidation "trailing whitespace" (New-SecurityEnv $validJwt "$validApi ") $false
Assert-SecurityValidation "whitespace inside quotes" (New-SecurityEnv " '$validJwt '" $validApi) $false
Assert-SecurityValidation "quoted short value" (New-SecurityEnv '"123456789012345678901234567890"' $validApi) $false
Assert-SecurityValidation "non-ASCII JWT secret" (New-SecurityEnv ("密" * 34) $validApi) $false
Assert-SecurityValidation "non-ASCII API secret" (New-SecurityEnv $validJwt ("密" * 34)) $false
Assert-SecurityValidation "non-ASCII runner token" ((New-SecurityEnv $validJwt $validApi) + "`nSANDBOX_RUNNER_TOKEN=$('密' * 34)") $false
foreach ($alias in @('${JWT_SECRET_KEY}', '${API_KEY_DERIVATION_SECRET}')) {
    Assert-SecurityValidation "reused runner token" ((New-SecurityEnv $validJwt $validApi) + "`nSANDBOX_RUNNER_TOKEN=$alias") $false
}
$references = New-SecurityEnv '${FIRST_APPLICATION_SECRET_FOR_TESTS}' '${SECOND_APPLICATION_SECRET_FOR_TESTS}'
foreach ($invalid in @($validJwt, "", "short")) {
    $values = "FIRST_APPLICATION_SECRET_FOR_TESTS=$validJwt`nSECOND_APPLICATION_SECRET_FOR_TESTS=$invalid`n"
    Assert-SecurityValidation "reused, empty or short secret after interpolation" ($values + $references) $false
}

Write-Host "PowerShell security environment validation matrix passed."

# 初始化只在文件不存在时生成配置。后续调用不补缺，不替换。
$caseDirectory = Join-Path ([IO.Path]::GetTempPath()) ("yuxi-init-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $caseDirectory | Out-Null
Push-Location $caseDirectory
try {
    $env:YUXI_INIT_NON_INTERACTIVE = '1'
    $env:YUXI_INIT_SKIP_IMAGES = '1'
    $env:SILICONFLOW_API_KEY = 'synthetic-test-key'
    $env:JWT_SECRET_KEY = $validJwt
    $env:API_KEY_DERIVATION_SECRET = $validApi
    $env:SANDBOX_RUNNER_TOKEN = $validJwt
    & $PowerShellPath -NoProfile -NonInteractive -File $InitScript *> $null
    if ($LASTEXITCODE -eq 0 -or (Test-Path .env)) { throw 'Initialization accepted a reused runner token.' }

    Remove-Item Env:SANDBOX_RUNNER_TOKEN
    & $PowerShellPath -NoProfile -NonInteractive -File $InitScript *> $null
    if ($LASTEXITCODE -ne 0) { throw 'Fresh initialization failed.' }
    $first = Get-Content .env -Raw
    if ($first -cnotmatch '(?m)^YUXI_ENCRYPTION_KEY=[A-Za-z0-9_-]{43}=\r?$' -or
        $first -cnotmatch '(?m)^SANDBOX_RUNNER_TOKEN=[a-f0-9]{64}\r?$' -or
        $first -cnotmatch '(?m)^SANDBOX_BACKEND=container\r?$') {
        throw 'Missing generated credentials or default container backend.'
    }
    foreach ($name in 'JWT_SECRET_KEY', 'API_KEY_DERIVATION_SECRET', 'SILICONFLOW_API_KEY') {
        if (!$first.Contains("$name=$([Environment]::GetEnvironmentVariable($name))")) { throw "$name was not saved." }
        Remove-Item -LiteralPath "Env:$name"
    }
    & $PowerShellPath -NoProfile -NonInteractive -File $InitScript *> $null
    if ($LASTEXITCODE -ne 0 -or (Get-Content .env -Raw) -cne $first) { throw 'Recheck changed the file.' }

    $env:YUXI_ENCRYPTION_KEY = [Convert]::ToBase64String([byte[]]::new(32))
    foreach ($content in $first, "SILICONFLOW_API_KEY=synthetic-test-key`n") {
        Set-Content -Path .env -Value $content -NoNewline -Encoding utf8NoBOM
        & $PowerShellPath -NoProfile -NonInteractive -File $InitScript *> $null
        if ($LASTEXITCODE -eq 0 -or (Get-Content .env -Raw) -cne $content) {
            throw 'Existing configuration must reject key rotation and missing fields.'
        }
    }
    if ((Get-ChildItem -Force).Count -ne 1) { throw 'Initialization left temporary files.' }
} finally {
    Pop-Location
    Remove-Item -LiteralPath $caseDirectory -Recurse -Force
}
Write-Host "PowerShell initialization and read-only rechecks passed."
