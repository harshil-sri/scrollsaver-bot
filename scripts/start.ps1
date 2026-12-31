# Runs the Scroll Saver bot and restarts it if it crashes. Started at login by the ScrollSaver task.
# Exit codes from the bot that mean "the setup must be fixed" (token missing, owner id missing, lock held)
# make this script stop and log why. Restarting would not help, so it does not loop every 10 s.
$root = Split-Path -Parent $PSScriptRoot
$py   = Join-Path $root '.venv\Scripts\pythonw.exe'
$log  = Join-Path $HOME '.local\state\scrollsaver\start.log'
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null
$stopReasons = @{
    3 = 'token missing (SCROLLSAVER_HTTP_API_TOKEN); set it and sign in again'
    4 = 'owner id missing (set SCROLLSAVER_OWNER_ID and sign in again)'
    5 = 'lock held: another copy of the bot is already running'
}
function Write-StartLog([string]$message) {
    "$(Get-Date -Format s) $message" | Add-Content $log
}
# A task can miss or hold stale user env vars changed after sign-in (a rotated token), so the user value
# in the registry wins over the inherited one. Values are never logged.
$keys = 'SCROLLSAVER_HTTP_API_TOKEN', 'SCROLLSAVER_OWNER_ID', 'SCROLLSAVER_NOTION_PAGE_ID', 'NOTION_ACCESS_TOKEN', 'GEMINI_API_KEY', 'GROQ_API_KEY', 'OPENROUTER_API_KEY',
        'FREELLMAPI_API_KEY', 'GITHUB_PERSONAL_ACCESS_TOKEN', 'TAVILY_API_KEY', 'FIRECRAWL_API_KEY'
foreach ($key in $keys) {
    $value = [Environment]::GetEnvironmentVariable($key, 'User')
    if ($value) { [Environment]::SetEnvironmentVariable($key, $value, 'Process') }
}
if (-not $env:SCROLLSAVER_HTTP_API_TOKEN) {
    Write-StartLog "stopped (exit 3): $($stopReasons[3]). Not restarting."
    exit 3
}
Set-Location $root
while ($true) {
    $p = Start-Process $py -ArgumentList '-m', 'scrollsaver.bot' -WorkingDirectory $root -WindowStyle Hidden -PassThru -Wait
    $code = $p.ExitCode
    if ($stopReasons.ContainsKey($code)) {
        Write-StartLog "stopped (exit $code): $($stopReasons[$code]). Not restarting."
        exit $code
    }
    Write-StartLog "bot exited with code $code, restarting in 10s"
    Start-Sleep 10
}
