[CmdletBinding()]
param(
    [string]$Python,
    [switch]$SkipInstall,
    [switch]$SkipSmoke
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

function Find-Python {
    if ($Python) {
        if (-not (Test-Path -LiteralPath $Python)) { throw "Python not found: $Python" }
        return (Resolve-Path -LiteralPath $Python).Path
    }
    $candidates = @(
        (Join-Path $Root ".build-venv\Scripts\python.exe"),
        (Join-Path $env:USERPROFILE ".workbuddy\binaries\python\versions\3.13.12\python.exe"),
        (Join-Path $env:USERPROFILE ".workbuddy\binaries\python\envs\default\Scripts\python.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    throw "Python 3.12+ not found. Pass -Python with an explicit path."
}

$BootstrapPython = Find-Python
$BuildPython = Join-Path $Root ".build-venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $BuildPython)) {
    Write-Host "[1/6] Create isolated Model Factory build environment"
    & $BootstrapPython -m venv (Join-Path $Root ".build-venv")
    if ($LASTEXITCODE -ne 0) { throw "Could not create build environment" }
}
if (-not $SkipInstall) {
    Write-Host "[2/6] Install Python build dependencies"
    & $BuildPython -m pip install --disable-pip-version-check -r (Join-Path $Root "desktop\requirements-app.txt")
    if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed" }
}

$Npm = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source
if (-not $Npm) { throw "npm.cmd not found; install Node.js 18+." }
Write-Host "[3/6] Verify backend and frontend"
Push-Location (Join-Path $Root "backend")
try {
    & $BuildPython -m ruff check .
    if ($LASTEXITCODE -ne 0) { throw "Backend Ruff failed" }
    & $BuildPython -m pytest
    if ($LASTEXITCODE -ne 0) { throw "Backend pytest failed" }
} finally { Pop-Location }

Push-Location (Join-Path $Root "frontend")
try {
    if (-not (Test-Path -LiteralPath "node_modules")) {
        & $Npm ci
        if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
    }
    & $Npm run check
    if ($LASTEXITCODE -ne 0) { throw "Frontend check failed" }
    & $Npm test
    if ($LASTEXITCODE -ne 0) { throw "Frontend test failed" }
    Write-Host "[4/6] Build production frontend"
    & $Npm run build
    if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }
} finally { Pop-Location }

if (-not (Test-Path -LiteralPath (Join-Path $Root "frontend\dist\index.html"))) {
    throw "frontend/dist/index.html was not generated"
}

Write-Host "[5/6] Build PyInstaller onedir"
& $BuildPython -m PyInstaller --noconfirm --clean (Join-Path $Root "desktop\NovelModelFactory.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
$Exe = Join-Path $Root "dist\NovelModelFactory\NovelModelFactory.exe"
if (-not (Test-Path -LiteralPath $Exe)) { throw "Missing executable: $Exe" }
$Internal = Join-Path $Root "dist\NovelModelFactory\_internal"
$EvaluationMigration = Join-Path $Internal "model_factory\core\migrations\0007_mf0_model_selection_evaluation.sql"
if (-not (Test-Path -LiteralPath $EvaluationMigration -PathType Leaf)) {
    throw "Missing packaged MF-0 evaluation migration: $EvaluationMigration"
}
$LocalSmokeMigration = Join-Path $Internal "model_factory\core\migrations\0009_mf0_local_gguf_smoke.sql"
if (-not (Test-Path -LiteralPath $LocalSmokeMigration -PathType Leaf)) {
    throw "Missing packaged MF-0 local GGUF smoke migration: $LocalSmokeMigration"
}
$Mf1SourceMigration = Join-Path $Internal "model_factory\core\migrations\0010_mf1_source_partition.sql"
if (-not (Test-Path -LiteralPath $Mf1SourceMigration -PathType Leaf)) {
    throw "Missing packaged MF-1 source migration: $Mf1SourceMigration"
}
$Mf5LogMigration = Join-Path $Internal "model_factory\core\migrations\0017_mf5_training_log_projection.sql"
if (-not (Test-Path -LiteralPath $Mf5LogMigration -PathType Leaf)) {
    throw "Missing packaged MF-5 training log migration: $Mf5LogMigration"
}
$Mf0ChunkLifecycleMigration = Join-Path $Internal "model_factory\core\migrations\0018_mf0_selection_chunk_lifecycle.sql"
if (-not (Test-Path -LiteralPath $Mf0ChunkLifecycleMigration -PathType Leaf)) {
    throw "Missing packaged MF-0 chunk lifecycle migration: $Mf0ChunkLifecycleMigration"
}
$PackagedContractAssets = [ordered]@{
    model_lock_sha256 = "model_factory\mf0\config\model-candidates.lock.json"
    selection_gate_sha256 = "model_factory\mf0\config\model-selection-gate.v1.json"
    gold_policy_sha256 = "model_factory\mf0\config\model-selection-gold-policy.v1.json"
    response_schema_sha256 = "model_factory\mf0\config\book-atom-candidate.v1.schema.json"
    prompt_sha256 = "model_factory\mf0\prompts\book-atom-extraction.v2.txt"
    toolchain_lock_sha256 = "model_factory\mf0\config\toolchain-lock.v1.json"
    python_requirements_lock_sha256 = "model_factory\mf0\config\python-requirements.lock.txt"
    preflight_runner_sha256 = "remote\mf0_preflight.py"
    toolchain_bootstrap_runner_sha256 = "remote\mf0_toolchain_bootstrap.py"
    base_inference_runner_sha256 = "remote\mf0_base_inference.py"
    qlora_runtime_runner_sha256 = "remote\mf0_qlora_runtime.py"
}
$PackagedContractHashes = [ordered]@{}
foreach ($entry in $PackagedContractAssets.GetEnumerator()) {
    $Asset = Join-Path $Internal $entry.Value
    if (-not (Test-Path -LiteralPath $Asset -PathType Leaf)) {
        throw "Missing packaged MF-0 contract asset: $Asset"
    }
    $PackagedContractHashes[$entry.Key] = (Get-FileHash -LiteralPath $Asset -Algorithm SHA256).Hash.ToLowerInvariant()
}

if (-not $SkipSmoke) {
    Write-Host "[6/6] Run packaged API/database and GUI lifecycle smoke tests"
    $RunId = (Get-Date -Format "yyyyMMdd-HHmmssfff") + "-" + [guid]::NewGuid().ToString("N").Substring(0, 8)
    $SmokeRoot = Join-Path $Root ("build\smoke-runs\" + $RunId)
    New-Item -ItemType Directory -Path $SmokeRoot | Out-Null
    $ApiSmokeData = Join-Path $SmokeRoot "api-clean-home"
    $GuiSmokeData = Join-Path $SmokeRoot "gui-clean-home"
    if ((Test-Path -LiteralPath $ApiSmokeData) -or (Test-Path -LiteralPath $GuiSmokeData)) {
        throw "Smoke generation must start with absent data homes: $RunId"
    }
    foreach ($case in @(
        @{ Name = "api"; Data = $ApiSmokeData; Args = "--smoke-test --data-dir `"$ApiSmokeData`""; Timeout = 60000 },
        @{ Name = "gui"; Data = $GuiSmokeData; Args = "--gui-smoke-test --data-dir `"$GuiSmokeData`""; Timeout = 30000 }
    )) {
        $Process = Start-Process -FilePath $Exe -ArgumentList $case.Args -WindowStyle Hidden -PassThru
        try {
            if (-not $Process.WaitForExit($case.Timeout)) {
                Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
                throw "$($case.Name) smoke timed out"
            }
            $Process.Refresh()
            if ($Process.ExitCode -ne 0) { throw "$($case.Name) smoke failed: $($Process.ExitCode)" }
            if (-not (Test-Path -LiteralPath $case.Data)) {
                throw "$($case.Name) smoke did not initialize its clean data home"
            }
        } finally {
            if (-not $Process.HasExited) { Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue }
            $Process.Dispose()
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $ApiSmokeData "database\model-factory.sqlite3"))) {
        throw "API smoke did not create the independent SQLite database"
    }
    $Mf1SmokeReceiptPath = Join-Path $ApiSmokeData "mf1a-packaged-smoke-receipt.json"
    if (-not (Test-Path -LiteralPath $Mf1SmokeReceiptPath)) {
        throw "API smoke did not complete the MF-1A real vertical slice"
    }
    try {
        $Mf1SmokeReceipt = Get-Content -LiteralPath $Mf1SmokeReceiptPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        throw "MF-1A packaged smoke receipt is invalid JSON"
    }
    if (
        $Mf1SmokeReceipt.schema -ne "model-factory-mf1a-packaged-smoke/v1" -or
        $Mf1SmokeReceipt.restart_readback -ne "pass" -or
        $Mf1SmokeReceipt.manifest_validation -ne "pass" -or
        [string]::IsNullOrWhiteSpace($Mf1SmokeReceipt.project_id) -or
        [string]::IsNullOrWhiteSpace($Mf1SmokeReceipt.import_session_id) -or
        [string]::IsNullOrWhiteSpace($Mf1SmokeReceipt.source_work_id) -or
        [string]::IsNullOrWhiteSpace($Mf1SmokeReceipt.source_document_id) -or
        [string]::IsNullOrWhiteSpace($Mf1SmokeReceipt.partition_plan_id) -or
        $Mf1SmokeReceipt.partition_root_sha256 -notmatch '^[0-9a-f]{64}$' -or
        $Mf1SmokeReceipt.partition_manifest_sha256 -notmatch '^[0-9a-f]{64}$'
    ) {
        throw "MF-1A packaged smoke receipt does not prove the required vertical slice"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $GuiSmokeData "window.json"))) {
        throw "GUI smoke did not complete the real close lifecycle"
    }
    $Receipt = [ordered]@{
        schema = "model-factory-packaged-smoke/v1"
        run_id = $RunId
        executable = "dist/NovelModelFactory/NovelModelFactory.exe"
        executable_sha256 = (Get-FileHash -LiteralPath $Exe -Algorithm SHA256).Hash
        api_clean_home = ("build/smoke-runs/" + $RunId + "/api-clean-home")
        gui_clean_home = ("build/smoke-runs/" + $RunId + "/gui-clean-home")
        api_exit_code = 0
        gui_exit_code = 0
        packaged_credential_backend = "keyring.backends.Windows.WinVaultKeyring"
        packaged_credential_round_trip = "pass-and-deleted"
        model_lock_sha256 = $PackagedContractHashes.model_lock_sha256
        selection_gate_sha256 = $PackagedContractHashes.selection_gate_sha256
        gold_policy_sha256 = $PackagedContractHashes.gold_policy_sha256
        response_schema_sha256 = $PackagedContractHashes.response_schema_sha256
        prompt_sha256 = $PackagedContractHashes.prompt_sha256
        toolchain_lock_sha256 = $PackagedContractHashes.toolchain_lock_sha256
        python_requirements_lock_sha256 = $PackagedContractHashes.python_requirements_lock_sha256
        preflight_runner_sha256 = $PackagedContractHashes.preflight_runner_sha256
        toolchain_bootstrap_runner_sha256 = $PackagedContractHashes.toolchain_bootstrap_runner_sha256
        base_inference_runner_sha256 = $PackagedContractHashes.base_inference_runner_sha256
        qlora_runtime_runner_sha256 = $PackagedContractHashes.qlora_runtime_runner_sha256
        evaluation_migration_0007_sha256 = (Get-FileHash -LiteralPath $EvaluationMigration -Algorithm SHA256).Hash.ToLowerInvariant()
        local_gguf_smoke_migration_0009_sha256 = (Get-FileHash -LiteralPath $LocalSmokeMigration -Algorithm SHA256).Hash.ToLowerInvariant()
        mf1_source_migration_0010_sha256 = (Get-FileHash -LiteralPath $Mf1SourceMigration -Algorithm SHA256).Hash.ToLowerInvariant()
        mf5_training_log_migration_0017_sha256 = (Get-FileHash -LiteralPath $Mf5LogMigration -Algorithm SHA256).Hash.ToLowerInvariant()
        mf0_chunk_lifecycle_migration_0018_sha256 = (Get-FileHash -LiteralPath $Mf0ChunkLifecycleMigration -Algorithm SHA256).Hash.ToLowerInvariant()
        mf1a_project_id = $Mf1SmokeReceipt.project_id
        mf1a_import_session_id = $Mf1SmokeReceipt.import_session_id
        mf1a_source_work_id = $Mf1SmokeReceipt.source_work_id
        mf1a_source_document_id = $Mf1SmokeReceipt.source_document_id
        mf1a_partition_plan_id = $Mf1SmokeReceipt.partition_plan_id
        mf1a_partition_root_sha256 = $Mf1SmokeReceipt.partition_root_sha256
        mf1a_partition_manifest_sha256 = $Mf1SmokeReceipt.partition_manifest_sha256
        mf1a_restart_readback = $Mf1SmokeReceipt.restart_readback
        mf1a_manifest_validation = $Mf1SmokeReceipt.manifest_validation
        completed_at = (Get-Date).ToString("o")
    }
    $Receipt | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $SmokeRoot "receipt.json") -Encoding UTF8
    Write-Host "Packaged smoke receipt: build\smoke-runs\$RunId\receipt.json"
} else {
    Write-Host "[6/6] Smoke tests skipped"
}
Write-Host "Build succeeded: $Exe" -ForegroundColor Green
