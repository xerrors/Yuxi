# 使用本地 Docker 替身验证镜像拉取、标签及失败退出码。
$ErrorActionPreference = "Stop"
$pullScript = (Resolve-Path (Join-Path $PSScriptRoot "../pull_image.ps1")).Path
$caseDirectory = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ("yuxi-docker-images-" + [guid]::NewGuid().ToString("N")))
$state = @{}

function docker {
    $global:LASTEXITCODE = 0
    switch ($args[0]) {
        "pull" {
            if ($args[1] -like "m.daocloud.io/*") {
                if ($state.FailMirror) { $global:LASTEXITCODE = 21 }
                else { Set-Content -Path (Join-Path $caseDirectory "mirror") -Value "fixture image" }
            } elseif ($state.FailOrigin) {
                $global:LASTEXITCODE = 22
            } elseif ($args[1] -eq "yuxi-audit-test:1") {
                Set-Content -Path (Join-Path $caseDirectory "original") -Value "fixture image"
            }
        }
        "tag" {
            if ($state.FailTag) { $global:LASTEXITCODE = 23 }
            else { Copy-Item (Join-Path $caseDirectory "mirror") (Join-Path $caseDirectory "original") }
        }
        "rmi" { Remove-Item (Join-Path $caseDirectory "mirror") -ErrorAction SilentlyContinue }
    }
}

try {
    $original = Join-Path $caseDirectory "original"
    $mirror = Join-Path $caseDirectory "mirror"
    foreach ($scenario in @(
        @{ Mirror = $false; Origin = $false; Tag = $false; Status = 0 },
        @{ Mirror = $true; Origin = $false; Tag = $false; Status = 0 },
        @{ Mirror = $true; Origin = $true; Tag = $false; Status = 22 },
        @{ Mirror = $false; Origin = $false; Tag = $true; Status = 23 }
    )) {
        $state.FailMirror = $scenario.Mirror
        $state.FailOrigin = $scenario.Origin
        $state.FailTag = $scenario.Tag
        $output = & $pullScript "yuxi-audit-test:1" *>&1
        if ($LASTEXITCODE -ne $scenario.Status) {
            throw "Image pull returned $LASTEXITCODE instead of $($scenario.Status).`n$($output -join "`n")"
        }
        if ($scenario.Status -eq 0) {
            if ((Get-Content -LiteralPath $original) -ne "fixture image" -or (Test-Path -LiteralPath $mirror)) {
                throw "Image pull did not publish the original tag."
            }
        } elseif (Test-Path -LiteralPath $original) {
            throw "A failed image pull published the original tag."
        }
        Remove-Item -LiteralPath $original, $mirror -ErrorAction SilentlyContinue
    }
} finally {
    Remove-Item -LiteralPath $caseDirectory -Recurse -Force
}
