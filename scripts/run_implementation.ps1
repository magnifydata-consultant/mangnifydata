<#
.SYNOPSIS
    run_implementation.ps1. Orchestrates the full
    post-discovery implementation flow (bulk governance approval ->
    glossary/metrics/facts suggestion -> review -> business rules ->
    review -> synonym backfill -> deterministic facts -> AI layer ->
    description review -> re-embed -> smoke test) as ONE resumable,
    logged run.

.DESCRIPTION
    PROGRESS (which step, which phase within a review step) lives in the
    database -- implementation_run_state, the same rows the UI's Run
    Implementation page reads and writes. A run started
    here shows up on that page, Retry/Re-run there and -ResetStep here act on
    the same record, and a shared lock stops this script and the page from
    running the same workspace at once. implementation_log.<tenant>.txt is
    still written here as the full local history; key lines also go to the
    page's live log. Re-running resumes -- it never restarts a step already
    marked "success", and a review step paused mid-way picks up exactly where
    it left off. A earlier implementation_state.<tenant>.json is imported
    once, then renamed.

    On the FIRST run only (no implementation_mode.<tenant>.txt, or
    -ForceMode), asks ONE question: run fully LLM-driven, with no human
    review at any checkpoint? The answer is saved in that file and never
    asked again for this tenant's implementation.

    HUMAN mode: at every review-template checkpoint, the script
    generates the workbook, prints exactly where it is and what to do,
    and EXITS (exit code 0, not an error). The person opens the file,
    sets `decision` (or `use_ai_description`) using the review_
    template.py mechanism exactly as already documented, saves it, and
    re-runs this script. The script detects the file's new modification
    time and proceeds to apply automatically.

    LLM mode: at the same checkpoints, the script instead calls
    auto_review_template.py (or, for the Round 1 checkpoint,
    apply_governance_policy.py) against the REAL generated data, writes
    decisions into the same workbook, and applies it -- one pass, no
    prompts, no pauses.

.PARAMETER TenantId
    Tenant to run the flow for. Required -- there is no built-in tenant.

.PARAMETER Retry
    Retry a step whose last recorded status was "failed" instead of
    stopping with an error (the default -- a failed step is NOT
    silently retried on a plain re-run; understand why it failed first).

.PARAMETER ForceMode
    Re-ask the LLM/human question even if a mode is already recorded
    for this tenant.

.PARAMETER ResetStep
    Clear ONE step's recorded progress so it runs again on this pass (the
    same as the Re-run/Retry button on the Run Implementation page).

.PARAMETER ResetAll
    Clear every step's recorded progress for this tenant and start over
    from Round 1 (what deleting the JSON state file used to do).

.PARAMETER StopAfter
    Stop cleanly once this step is done (whether it ran now or was already
    done), so the implementation can be run stage by stage and each stage
    checked before the next. Re-run without it -- or with a
    later step -- to continue. Example: -StopAfter consultant_understand

.PARAMETER Actor
    Identity string recorded as reviewed_by/updated_by on every apply.
    Default: "pipeline" (human mode) / "system:auto_implementation"
    (LLM mode).

.EXAMPLE
    .\run_implementation.ps1 -TenantId <tenant>
    # First run: asks the LLM/human question, then runs until the first
    # checkpoint (human mode) or all the way through (LLM mode).
    .\run_implementation.ps1 -TenantId <tenant>
    # Any later run: resumes exactly where it left off.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$TenantId,
    [switch]$Retry,
    [switch]$ForceMode,
    [string]$Actor = $null,
    [string]$ResetStep = $null,
    [switch]$ResetAll,
    [string]$StopAfter = $null,
    [string]$Reason = $null   # optional -- why you are running it (shown on the Journey page)
)

$ErrorActionPreference = "Stop"

# real bug, live-diagnosed from a user's actual failure
# PowerShell binds a NAMED parameter's value from the very next token
# regardless of what that token looks like, so `-Actor --Retry` (a common,
# easy typo -- Unix tools use double-dash flags, PowerShell uses single-dash)
# does NOT trigger the -Retry switch at all; it silently sets $Actor to the
# literal string "--Retry" instead. That string then flows straight into
# every -Actor-using Invoke-DockerPython call this session
# (Invoke-ReviewStep's "review_template.py apply --actor --Retry" is exactly
# what was observed), where Python's argparse sees a token starting with
# "--" where it expects --actor's VALUE, doesn't recognize it as a valid
# option either, and exits(2) -- a genuinely confusing failure two layers
# away from its real cause. Caught here, at the earliest possible point,
# with a specific, actionable message instead of a cryptic argparse exit.
if ($Actor -and $Actor.StartsWith("-")) {
    Write-Host "ERROR: -Actor was given the value '$Actor', which looks like a flag, not a name." -ForegroundColor Red
    Write-Host "  This usually means a switch was typed with a double dash (--Retry, --ForceMode) and" -ForegroundColor Red
    Write-Host "  PowerShell silently swallowed it as -Actor's value instead of recognizing it as a switch." -ForegroundColor Red
    Write-Host "  PowerShell parameters always use a SINGLE dash, e.g.:" -ForegroundColor Red
    Write-Host "    .\scripts\run_implementation.ps1 -TenantId $TenantId -Retry -Actor 'your_name'" -ForegroundColor Yellow
    exit 1
}
$ScriptRoot    = $PSScriptRoot
$ProjectRoot   = Split-Path -Parent $ScriptRoot
$StateFile     = Join-Path $ScriptRoot "implementation_state.$TenantId.json"
$LogFile       = Join-Path $ScriptRoot "implementation_log.$TenantId.txt"
$WorkDirHost   = Join-Path $ProjectRoot "review_workbooks"   # bind-mounted into the app container as /app/review_workbooks
$WorkDirDocker = "/app/review_workbooks"
New-Item -ItemType Directory -Force -Path $WorkDirHost | Out-Null

# ---------------------------------------------------------------------------
# Logging -- every line goes to both the console and the log file.
# ---------------------------------------------------------------------------
function Write-LogFile {
    # real bug hit on the very first live run
    # `Add-Content` failed with "file...being used by another process"
    # (transient Windows file-lock contention, e.g. AV/indexing on a
    # just-created file) and, because $ErrorActionPreference was "Stop"
    # at script scope, that ONE failed write aborted the whole run.
    # Retried with backoff instead of trusting a single attempt; if it
    # genuinely never succeeds, warn and keep going rather than losing
    # the whole run over a log line.
    param([string]$Text)
    $attempt = 0
    while ($attempt -lt 5) {
        try { Add-Content -Path $LogFile -Value $Text -ErrorAction Stop; return }
        catch { $attempt++; Start-Sleep -Milliseconds (150 * $attempt) }
    }
    Write-Host "WARNING: could not persist a log line after 5 attempts (continuing anyway): $Text" -ForegroundColor DarkYellow
}

function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $line = "{0} [{1}] {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Level, $Message
    switch ($Level) {
        "ERROR"  { Write-Host $line -ForegroundColor Red }
        "ACTION" { Write-Host $line -ForegroundColor Yellow }
        "WAIT"   { Write-Host $line -ForegroundColor Cyan }
        default  { Write-Host $line }
    }
    Write-LogFile $line
}

# ---------------------------------------------------------------------------
# State, lock and live log: SHARED WITH THE UI.
# Before progress lived in implementation_state.<tenant>.json on this
# machine, which the UI's Run Implementation page never read: a PowerShell
# run looked like "nothing started" there, a Start pressed in the UI re-ran
# everything, and nothing stopped the two running at once. Progress now lives
# in the database (implementation_run_state), the same rows the UI reads and
# writes, through implementation_state_cli.py -- which calls
# implementation_runner.py's own functions, so there is one implementation
# of the state rules, not two. Only the LLM/human MODE choice stays local
# (implementation_mode.<tenant>.txt): the UI asks for it on every Start.
# ---------------------------------------------------------------------------
$RunId          = [guid]::NewGuid().ToString("N").Substring(0, 12)
$ModeFile       = Join-Path $ScriptRoot "implementation_mode.$TenantId.txt"
$script:LockHeld    = $false
$script:CurrentStep = $null
$script:RanThisPass = @{}   # step ids executed in this invocation (post-checks only follow these)

function Test-DockerEngineError {
    # messages from Docker Desktop's engine, not from our code
    param([string] $Text)
    return ($Text -match "request returned Internal Server Error for API route" -or $Text -match "error during connect" -or
            $Text -match "dockerDesktopLinuxEngine" -or $Text -match "Cannot connect to the Docker daemon")
}

function Invoke-StateCli {
    # One call to implementation_state_cli.py inside the app container. Its
    # machine-readable reply is the stdout line starting "@@STATE@@ "; stderr
    # (Python logging) is dropped. EAP is relaxed for the native call only,
    # for the same reason as Invoke-DockerPython.
    param([Parameter(Mandatory)][string[]] $CliArgs, [string] $StdIn = $null)
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        # a Docker Desktop engine hiccup must not lose the run's STATE -- retried up to 3 times
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            if ($StdIn) {
                $out = $StdIn | & docker compose exec -T app python implementation_state_cli.py @CliArgs 2>&1
            } else {
                $out = & docker compose exec -T app python implementation_state_cli.py @CliArgs 2>&1
            }
            $rc = $LASTEXITCODE
            $engineError = @($out | Where-Object { Test-DockerEngineError "$_" }).Count -gt 0
            if (-not ($rc -ne 0 -and $engineError) -or $attempt -eq 3) { break }
            Start-Sleep -Seconds 15
        }
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    $reply = $null
    foreach ($line in @($out)) {
        $t = "$line"
        if ($t.StartsWith("@@STATE@@ ")) { $reply = $t.Substring(10) | ConvertFrom-Json }
    }
    return [PSCustomObject]@{ rc = $rc; reply = $reply }
}

function Assert-StateCli {
    param($Result, [string] $What, [int[]] $OkCodes = @(0))
    if ($OkCodes -notcontains $Result.rc) {
        throw "Could not $What (implementation_state_cli.py exit $($Result.rc)). Is the app container running and up to date? See DECISIONS.md #232."
    }
}

function Get-StepState {
    param($State = $null, [Parameter(Mandatory)][string] $Id)   # -State is accepted and ignored (earlier call shape)
    $r = Invoke-StateCli @("get", "--tenant-id", $TenantId, "--step", $Id)
    Assert-StateCli $r "read state for step '$Id'"
    if ($null -eq $r.reply) { throw "No state reply for step '$Id'. See DECISIONS.md #232." }
    return $r.reply
}

function Set-StepState {
    # $Fields keys are implementation_run_state columns: status, phase,
    # attempt_count, last_error, workbook_path, started_at, finished_at.
    # Timestamps: pass "now". $null clears a field. -LogLine also writes one
    # line to the shared run log, so the UI's live log shows the transition.
    param($State = $null, [Parameter(Mandatory)][string] $Id, [Parameter(Mandatory)][hashtable] $Fields,
          [string] $LogLine = $null, [string] $Level = "INFO")
    $cliArgs = @("set", "--tenant-id", $TenantId, "--step", $Id, "--run-id", $RunId)
    foreach ($k in $Fields.Keys) {
        $v = $Fields[$k]
        if ($null -eq $v) { $v = "null" }
        # Windows PowerShell 5.1 mangles embedded double quotes in native
        # arguments; a status/error text never needs them.
        $cliArgs += @("--field", ("{0}={1}" -f $k, ("$v" -replace '"', "'")))
    }
    if ($LogLine) { $cliArgs += @("--log", ($LogLine -replace '"', "'"), "--level", $Level) }
    Assert-StateCli (Invoke-StateCli $cliArgs) "record state for step '$Id'"
}

function Write-RunLog {
    # Mirrors one important line into the shared run log (the UI's live log).
    param([string] $Line, [string] $Level = "INFO", [string] $StepId = $null)
    $cliArgs = @("log", "--tenant-id", $TenantId, "--run-id", $RunId, "--level", $Level, "--line", ($Line -replace '"', "'"))
    if ($StepId) { $cliArgs += @("--step", $StepId) }
    Invoke-StateCli $cliArgs | Out-Null   # best effort: a lost log line never stops the run
}

function Release-RunLock {
    if ($script:LockHeld) {
        Invoke-StateCli @("lock-release", "--tenant-id", $TenantId, "--run-id", $RunId) | Out-Null
        $script:LockHeld = $false
    }
}

function Exit-Run {
    # Every exit after the lock is taken goes through here, so the lock is
    # never left behind for the UI to wait out (it would go stale after two
    # minutes anyway -- nothing heartbeats it once this script stops).
    param([int] $Code = 0)
    Release-RunLock
    exit $Code
}

function Reset-StepState {
    # resets exactly ONE step (the same row the UI's
    # Re-run/Retry button deletes).
    param($State = $null, [Parameter(Mandatory)][string] $Id)
    $r = Invoke-StateCli @("reset", "--tenant-id", $TenantId, "--step", $Id)
    Assert-StateCli $r "reset step '$Id'" @(0, 3)
    if ($r.rc -eq 3) {
        Write-Log "-ResetStep '$Id': no recorded state for this step -- nothing to reset (check the step id against the flow below)." "WARN"
        return $false
    }
    Write-Log "-ResetStep '$Id': cleared. It will run again from scratch on this pass."
    Write-RunLog "Step '$Id' reset from run_implementation.ps1." "INFO" $Id
    return $true
}

# ---------------------------------------------------------------------------
# docker compose exec wrapper -- takes a real PowerShell ARRAY of
# arguments, never a string that gets re-split. This is the ONE place
# every real script call in this flow goes through.: each
# script now runs under implementation_state_cli.py `exec`, which heartbeats
# the shared run lock for as long as the script runs (a single step can take
# over an hour), copies every output line into the UI's live log, and refuses
# to run if this run no longer holds the lock.
# ---------------------------------------------------------------------------
function Invoke-DockerPython {
    param([Parameter(Mandatory)][string[]] $PyArgs, [int[]] $AllowedExitCodes = @())
    Write-Log "RUN: python $($PyArgs -join ' ')"
    $execArgs = @("implementation_state_cli.py", "exec", "--tenant-id", $TenantId, "--run-id", $RunId)
    if ($script:CurrentStep) { $execArgs += @("--step", $script:CurrentStep) }
    $execArgs += "--"
    $execArgs += $PyArgs
    # stderr merged into the pipeline would turn every
    # Python logging line into a terminating error under EAP=Stop -- relaxed
    # for just this native call.
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    # Docker Desktop itself sometimes fails to answer ("request returned Internal Server Error for
    # API route ... dockerDesktopLinuxEngine ..."). That is the engine, not the step -- retried up to 3 times; the
    # pipeline's steps are safe to re-run (they redo only what is not done yet).
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $engineError = $false
        try {
            & docker compose exec -T app python @execArgs 2>&1 | ForEach-Object {
                $text = $_.ToString()
                if (Test-DockerEngineError $text) { $engineError = $true }
                Write-Host $text
                Write-LogFile $text
            }
            $rc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEAP
        }
        if (-not ($rc -ne 0 -and $engineError) -or $attempt -eq 3) { break }
        Write-Log "Docker Desktop did not answer (engine error, attempt $attempt of 3) -- retrying in 15 seconds." "WARN"
        Start-Sleep -Seconds 15
        $ErrorActionPreference = "Continue"
    }
    if ($rc -eq 5) { Write-Log "This run lost the shared run lock (another run took over) -- stopping." "ERROR" }
    if ($rc -ne 0 -and $AllowedExitCodes -notcontains $rc) { Write-Log "FAILED (exit $rc): python $($PyArgs -join ' ')" "ERROR" }
    return $rc
}

function Stop-OnRecordedFailure {
    # a step already recorded 'failed' and no -Retry. This
    # used to go through Fail-Step, which OVERWROTE the step's real error
    # ("command failed: python profiling.py ...") with "previous failure
    # recorded, use -Retry" -- harmless in a private JSON file, but the UI now
    # shows this state, so the actual cause would be lost. Leaves the record
    # untouched and just says what it is.
    param([Parameter(Mandatory)][string] $Id, $Step)
    Write-Log "Step '$Id' failed last time: $($Step.last_error)" "ERROR"
    Write-Log "Re-run with -Retry to retry it once you've investigated (or press Retry on the Run Implementation page)." "ERROR"
    Exit-Run 1
}

function Fail-Step {
    param($State = $null, [Parameter(Mandatory)][string] $Id, [string] $Reason)
    Set-StepState -Id $Id -Fields @{ status = "failed"; last_error = $Reason; finished_at = "now" } `
        -LogLine "[$Id] FAILED: $Reason" -Level "ERROR"
    Write-Log "Step '$Id' FAILED: $Reason" "ERROR"
    Write-Log "Re-run with -Retry to retry this step once you've investigated (or press Retry on the Run Implementation page)." "ERROR"
    Exit-Run 1
}

# ---------------------------------------------------------------------------
# Step 0 -- take the shared run lock, carry over any old JSON state once,
# apply -ResetAll/-ResetStep, and settle the mode.
# ---------------------------------------------------------------------------
$lock = Invoke-StateCli @("lock-acquire", "--tenant-id", $TenantId, "--run-id", $RunId)
if ($lock.rc -eq 4) {
    $h = $lock.reply.holder
    Write-Log "Another implementation run is already in progress for '$TenantId' (run $($h.run_id), started $($h.started_at), last heartbeat $($h.heartbeat_at)) -- from the Run Implementation page or another PowerShell window. Not starting a second one." "ERROR"
    Write-Log "Wait for it to finish, or stop it. A run that died is released automatically about two minutes after its last heartbeat." "ERROR"
    exit 1
}
Assert-StateCli $lock "take the run lock"
$script:LockHeld = $true

# stop up front, with a plain instruction, if apply_schema.py
# wasn't run after deploying new code (the real failure this prevents: an hour of
# describe_schema, then "relation glossary_clarification does not exist").
$schema = Invoke-StateCli @("schema-check")
if ($schema.rc -eq 6) {
    Write-Log $schema.reply.problem "ERROR"
    Write-RunLog $schema.reply.problem "ERROR"
    Exit-Run 1
}
Assert-StateCli $schema "check the database schema"

# journal whatever happened before this run (idempotent; never blocks the run).
$journal = Invoke-StateCli @("journal-backfill", "--tenant-id", $TenantId)
if ($journal.rc -ne 0) { Write-Log "Could not update the engagement journal from history (the run continues)." "WARN" }

# validate -StopAfter against the real step list (one source of truth: implementation_runner.STEPS).
if ($StopAfter) {
    $stepList = Invoke-StateCli @("steps")
    Assert-StateCli $stepList "read the step list"
    if (@($stepList.reply.steps) -notcontains $StopAfter) {
        Write-Log "-StopAfter '$StopAfter' is not a step. Valid steps, in order: $(@($stepList.reply.steps) -join ', ')" "ERROR"
        Exit-Run 1
    }
    Write-Log "This run will stop after step '$StopAfter'."
}

# one-time carry-over of a earlier JSON state file, so
# switching to the shared state never throws recorded progress away. The
# database wins if it already has state for this tenant.
if (Test-Path $StateFile) {
    $raw = Get-Content $StateFile -Raw -ErrorAction SilentlyContinue
    if ($raw -and $raw.Trim().Length -gt 0) {
        $imp = Invoke-StateCli @("import-json", "--tenant-id", $TenantId) -StdIn $raw
        if ($imp.rc -eq 0 -and $imp.reply) {
            if ($imp.reply.skipped_existing_db_state -gt 0) {
                Write-Log "Found old $StateFile, but the database already has progress for '$TenantId' -- keeping the database's, not importing." "WARN"
            } else {
                Write-Log "Imported $($imp.reply.imported) step(s) of progress from old $StateFile into the shared state (DECISIONS.md #232)."
                if ($imp.reply.unknown_steps.Count -gt 0) { Write-Log "  Not imported (no longer pipeline steps): $($imp.reply.unknown_steps -join ', ')" "WARN" }
            }
            if ($imp.reply.mode -and -not (Test-Path $ModeFile)) { Set-Content -Path $ModeFile -Value $imp.reply.mode }
            $done = "$StateFile.imported-" + (Get-Date -Format "yyyyMMdd-HHmmss")
            Move-Item -Path $StateFile -Destination $done
            Write-Log "Old state file kept for reference as $done (no longer read)."
        } else {
            Write-Log "Could not import old $StateFile (exit $($imp.rc)) -- left in place, continuing with the database's state." "WARN"
        }
    } else {
        Remove-Item $StateFile -ErrorAction SilentlyContinue
    }
}

if ($ResetAll) {
    Assert-StateCli (Invoke-StateCli @("reset-all", "--tenant-id", $TenantId)) "reset all steps"
    Write-Log "-ResetAll: every step's recorded progress cleared for '$TenantId' -- starting over from Round 1."
    Write-RunLog "All steps reset from run_implementation.ps1."
}
# handled before the main flow; the run then continues, so
# `-ResetStep facts_deterministic` resets it and re-runs it in one command.
if ($ResetStep) {
    Reset-StepState -Id $ResetStep | Out-Null
}

$Mode = $null
if (Test-Path $ModeFile) { $Mode = (Get-Content $ModeFile -Raw -ErrorAction SilentlyContinue).Trim() }
if ($Mode -notin @("llm", "human") -or $ForceMode) {
    Write-Log "Starting implementation flow for tenant '$TenantId'."
    $answer = Read-Host "Run this fully LLM-driven, with NO human review at any checkpoint? (y/n)"
    $Mode = if ($answer -match '^(y|yes)$') { "llm" } else { "human" }
    Set-Content -Path $ModeFile -Value $Mode
    Write-Log "Mode set to '$Mode' (recorded in $ModeFile -- will not be asked again for this tenant)."
} else {
    Write-Log "Resuming tenant '$TenantId' in '$Mode' mode (progress from the shared database state, run $RunId)."
}
$ActorWasGiven = [bool]$Actor
if (-not $Actor) { $Actor = if ($Mode -eq "llm") { "system:auto_implementation" } else { "pipeline" } }
# clarification answers always come from a PERSON, so they are
# never recorded as the automated reviewer, even in LLM mode.
$ClarificationActor = if ($ActorWasGiven) { $Actor } else { "user:clarification_workbook" }
Write-RunLog "Starting implementation run from run_implementation.ps1 (mode=$Mode, actor=$Actor)." "INFO"
# one line saying why this run happens -- the same function as the Python runner
$whyArgs = @("why", "--tenant-id", $TenantId, "--run-id", $RunId)
if ($StopAfter) { $whyArgs += @("--stop-after", $StopAfter) }
if ($ResetStep) { $whyArgs += @("--reset-step", $ResetStep) }
if ($ResetAll) { $whyArgs += @("--reset-all") }
if ($Reason) { $whyArgs += @("--reason", ($Reason -replace '"', "'")) }
$why = Invoke-StateCli $whyArgs
if ($why.reply -and $why.reply.why) { Write-Log $why.reply.why }

# ---------------------------------------------------------------------------
# Review-checkpoint handler -- generate -> [human pause | LLM auto-
# review (+ optional policy applier)] -> apply. Every review step below
# calls this one function; behavior never forks per-step.
# ---------------------------------------------------------------------------
function Invoke-ReviewStep {
    param(
        $State = $null,
        [Parameter(Mandatory)][string] $Id,
        [Parameter(Mandatory)][string] $WorkbookName,
        [switch] $GovernancePolicy,  # Round 1 only: apply_governance_policy.py instead of auto_review_template.py
        [switch] $Clarifications,    # glossary clarification pause -- always a human
        [switch] $ConsultantQuestions,  # the consultant's questions for the business -- always a human
        [switch] $VocabularySignoff     # waits for the business's sign-off -- always a human
    )
    $script:CurrentStep = $Id
    $step = Get-StepState -Id $Id
    if ($step.status -eq "success") { Write-Log "Step '$Id' already applied -- skipping."; Stop-IfRequested -Id $Id; return }
    if ($step.status -eq "failed" -and -not $Retry) { Stop-OnRecordedFailure -Id $Id -Step $step }
    if ($Clarifications) { Invoke-ClarificationStep -Id $Id -WorkbookName $WorkbookName -Step $step; Stop-IfRequested -Id $Id; return }
    if ($ConsultantQuestions) { Invoke-ConsultantQuestionsStep -Id $Id -WorkbookName $WorkbookName -Step $step; Stop-IfRequested -Id $Id; return }
    if ($VocabularySignoff) { Invoke-SignoffGate -Id $Id; Stop-IfRequested -Id $Id; return }

    $hostPath   = Join-Path $WorkDirHost $WorkbookName
    $dockerPath = "$WorkDirDocker/$WorkbookName"
    $phase = $step.phase

    if (-not $phase -or $phase -eq "pending") {
        Write-Log "[$Id] Generating review workbook -> $dockerPath"
        $rc = Invoke-DockerPython @("review_template.py", "generate", "--tenant-id", $TenantId, "--output", $dockerPath)
        if ($rc -ne 0) { Fail-Step -Id $Id -Reason "generate failed" }
        # started_at doubles as "generated at": the human-mode resume below
        # compares the workbook's modification time against it.
        Set-StepState -Id $Id -Fields @{ status = "in_progress"; phase = "generated"; workbook_path = $dockerPath; started_at = "now" }
        $step = Get-StepState -Id $Id
        $phase = "generated"
    }

    if ($phase -eq "generated") {
        if ($Mode -eq "human") {
            Write-Log "[$Id] HUMAN REVIEW REQUIRED." "ACTION"
            Write-Log "  1. Open: $hostPath" "ACTION"
            Write-Log "  2. Review the pending rows and set 'decision' (approve/reject) -- or 'use_ai_description' on Tables/Columns -- using the existing review_template.py mechanism." "ACTION"
            Write-Log "  3. Save the file (same path, or overwrite it)." "ACTION"
            Write-Log "  4. Re-run this script (.\run_implementation.ps1 -TenantId $TenantId) to continue." "ACTION"
            Set-StepState -Id $Id -Fields @{ status = "awaiting_human"; phase = "awaiting_human" } `
                -LogLine "[$Id] Waiting for human review of $WorkbookName (paused by run_implementation.ps1 -- finish it there: edit $hostPath and re-run the script)." -Level "ACTION"
            Write-Log "Pausing run here. Nothing else happens until the file above is reviewed and this script is re-run." "WAIT"
            Exit-Run 0
        } else {
            if ($GovernancePolicy) {
                Write-Log "[$Id] LLM mode -- applying the deterministic AI-approval policy (see apply_governance_policy.py's docstring for the exact rule) against $dockerPath"
                $rc = Invoke-DockerPython @("apply_governance_policy.py", "--file", $dockerPath)
            } else {
                Write-Log "[$Id] LLM mode -- reviewing real suggestion content in $dockerPath, no prompts"
                $rc = Invoke-DockerPython @("auto_review_template.py", "--file", $dockerPath, "--tenant-id", $TenantId)
            }
            if ($rc -ne 0) { Fail-Step -Id $Id -Reason "automated review failed" }
            Set-StepState -Id $Id -Fields @{ phase = "reviewed" }
            $phase = "reviewed"
        }
    }

    if ($phase -eq "awaiting_human") {
        $generatedAt = if ($step.started_at) { [datetime]$step.started_at } else { [datetime]::MinValue }
        if ((Test-Path $hostPath) -and ((Get-Item $hostPath).LastWriteTime -gt $generatedAt)) {
            Write-Log "[$Id] Edited workbook detected (modified since generation) -- proceeding to apply."
            Set-StepState -Id $Id -Fields @{ status = "in_progress"; phase = "reviewed" }
            $phase = "reviewed"
        } else {
            Write-Log "[$Id] Still waiting for human review of $hostPath -- nothing changed since generation. Exiting; re-run once it's edited and saved." "WAIT"
            Exit-Run 0
        }
    }

    if ($phase -eq "reviewed") {
        # a review completed on the Run Implementation page
        # points workbook_path at the UPLOADED copy, which lives in the UI's
        # own container -- applying this script's generated file instead
        # would apply an unedited workbook. Hand it back to the page.
        if ($step.workbook_path -and $step.workbook_path -ne $dockerPath) {
            Write-Log "[$Id] This review was completed on the Run Implementation page (reviewed workbook: $($step.workbook_path)). Finish the run there (press Start), or reset this step with -ResetStep $Id to review it again here." "ERROR"
            Exit-Run 1
        }
        Write-Log "[$Id] Applying $dockerPath (actor: $Actor)"
        $rc = Invoke-DockerPython @("review_template.py", "apply", "--tenant-id", $TenantId, "--file", $dockerPath, "--actor", $Actor)
        if ($rc -ne 0) { Fail-Step -Id $Id -Reason "apply failed" }
        Set-StepState -Id $Id -Fields @{ status = "success"; phase = "applied"; finished_at = "now"; last_error = $null } `
            -LogLine "[$Id] Applied successfully."
        Write-Log "[$Id] Applied successfully."
    }
    Stop-IfRequested -Id $Id
}

function Stop-IfRequested {
    # end the run cleanly after the requested step.
    param([Parameter(Mandatory)][string] $Id)
    if ($StopAfter -and $Id -eq $StopAfter) {
        Write-Log "Stopped after '$Id', as requested -- check this stage, then run the script again (without -StopAfter, or with a later step) to continue." "ACTION"
        Write-RunLog "Stopped after '$Id', as requested (run_implementation.ps1 -StopAfter)." "ACTION" $Id
        Exit-Run 0
    }
}

function Get-OpenClarifications {
    $r = Invoke-StateCli @("clarifications-open", "--tenant-id", $TenantId)
    Assert-StateCli $r "count open clarification questions"
    return [int]$r.reply.open
}

function Invoke-ClarificationStep {
    # same behaviour as implementation_runner.run_clarification_step():
    # nothing open -> done; otherwise write the workbook and PAUSE (human AND LLM mode);
    # an edited workbook -> apply the answers; anything still blank -> fresh workbook, pause again.
    param([Parameter(Mandatory)][string] $Id, [Parameter(Mandatory)][string] $WorkbookName, $Step)
    $hostPath   = Join-Path $WorkDirHost $WorkbookName
    $dockerPath = "$WorkDirDocker/$WorkbookName"
    if ($Step.phase -eq "awaiting_human") {
        $generatedAt = if ($Step.started_at) { [datetime]$Step.started_at } else { [datetime]::MinValue }
        if ((Test-Path $hostPath) -and ((Get-Item $hostPath).LastWriteTime -gt $generatedAt)) {
            Write-Log "[$Id] Answered workbook detected -- applying your answers."
            $rc = Invoke-DockerPython @("review_template.py", "apply-clarifications", "--tenant-id", $TenantId, "--file", $dockerPath, "--actor", $ClarificationActor)
            if ($rc -ne 0 -and $rc -ne 3) { Fail-Step -Id $Id -Reason "applying clarification answers failed" }
            if ($rc -eq 3) { Write-Log "[$Id] Some answers were not valid choices (see above) -- those questions stay open." "WARN" }
        } elseif ((Get-OpenClarifications) -gt 0) {
            Write-Log "[$Id] Still waiting for your answers in $hostPath -- nothing changed since it was written. Exiting; re-run once it's answered and saved." "WAIT"
            Exit-Run 0
        }
    }
    $open = Get-OpenClarifications
    if ($open -eq 0) {
        Set-StepState -Id $Id -Fields @{ status = "success"; phase = "applied"; finished_at = "now"; last_error = $null } `
            -LogLine "[$Id] No glossary clarification needed -- continuing."
        Write-Log "[$Id] No glossary clarification needed -- continuing."
        return
    }
    $rc = Invoke-DockerPython @("review_template.py", "generate-clarifications", "--tenant-id", $TenantId, "--output", $dockerPath)
    if ($rc -ne 0) { Fail-Step -Id $Id -Reason "writing the clarification workbook failed" }
    Set-StepState -Id $Id -Fields @{ status = "awaiting_human"; phase = "awaiting_human"; workbook_path = $dockerPath; started_at = "now" } `
        -LogLine "[$Id] CLARIFICATION REQUIRED: $open glossary binding(s) could not be decided confidently -- answer $WorkbookName and re-run the script." -Level "ACTION"
    Write-Log "[$Id] CLARIFICATION REQUIRED: $open glossary binding(s) could not be decided confidently from the available metadata." "ACTION"
    Write-Log "  The system is asking instead of guessing. This pause happens in LLM mode too." "ACTION"
    Write-Log "  1. Open: $hostPath (sheet 'Glossary Clarifications')." "ACTION"
    Write-Log "  2. For each row: read the question and options; put ONE option letter, 'none' or 'skip' in 'answer'." "ACTION"
    Write-Log "  3. Save it, then re-run: .\run_implementation.ps1 -TenantId $TenantId" "ACTION"
    Write-Log "Pausing run here until the questions are answered." "WAIT"
    Exit-Run 0
}

function Get-OpenConsultantQuestions {
    $r = Invoke-StateCli @("consultant-questions-open", "--tenant-id", $TenantId)
    Assert-StateCli $r "count the consultant's open questions"
    return [int]$r.reply.open
}

function Invoke-ConsultantQuestionsStep {
    # same behaviour as implementation_runner.run_consultant_questions_step():
    # nothing open -> refine with any answers and continue; otherwise write the workbook and PAUSE
    # (human AND LLM mode). Answers may also be given on the Business Understanding page.
    param([Parameter(Mandatory)][string] $Id, [Parameter(Mandatory)][string] $WorkbookName, $Step)
    $hostPath   = Join-Path $WorkDirHost $WorkbookName
    $dockerPath = "$WorkDirDocker/$WorkbookName"
    if ($Step.phase -eq "awaiting_human") {
        $generatedAt = if ($Step.started_at) { [datetime]$Step.started_at } else { [datetime]::MinValue }
        if ((Test-Path $hostPath) -and ((Get-Item $hostPath).LastWriteTime -gt $generatedAt)) {
            Write-Log "[$Id] Answered workbook detected -- applying your answers."
            $rc = Invoke-DockerPython @("consultant.py", "questions-apply", "--tenant-id", $TenantId, "--file", $dockerPath, "--actor", $ClarificationActor)
            if ($rc -ne 0 -and $rc -ne 3) { Fail-Step -Id $Id -Reason "applying the answers to the consultant's questions failed" }
            if ($rc -eq 3) { Write-Log "[$Id] Some answers could not be used (see above) -- those questions stay open." "WARN" }
        } elseif ((Get-OpenConsultantQuestions) -gt 0) {
            Write-Log "[$Id] Still waiting for answers (Business Understanding page, or $hostPath). Exiting; run again once they're answered." "WAIT"
            Exit-Run 0
        }
    }
    $open = Get-OpenConsultantQuestions
    if ($open -eq 0) {
        $rc = Invoke-DockerPython @("consultant.py", "refine", "--tenant-id", $TenantId, "--yes", "--actor", "system:consultant (answers by $ClarificationActor)")
        if ($rc -ne 0) { Fail-Step -Id $Id -Reason "the consultant could not take the answers into account (see the message above for what to fix)" }
        Set-StepState -Id $Id -Fields @{ status = "success"; phase = "applied"; finished_at = "now"; last_error = $null } `
            -LogLine "[$Id] No open questions for the business -- continuing."
        Write-Log "[$Id] No open questions for the business -- continuing."
        return
    }
    $rc = Invoke-DockerPython @("consultant.py", "questions-template", "--tenant-id", $TenantId, "--output", $dockerPath)
    if ($rc -ne 0) { Fail-Step -Id $Id -Reason "writing the consultant's questions workbook failed" }
    Set-StepState -Id $Id -Fields @{ status = "awaiting_human"; phase = "awaiting_human"; workbook_path = $dockerPath; started_at = "now" } `
        -LogLine "[$Id] QUESTIONS FOR THE BUSINESS: $open question(s) the data cannot answer -- answer them and re-run." -Level "ACTION"
    Write-Log "[$Id] QUESTIONS FOR THE BUSINESS: the consultant has $open question(s) the data cannot answer." "ACTION"
    Write-Log "  Answer them on the Business Understanding page, OR:" "ACTION"
    Write-Log "  1. Open: $hostPath (sheet 'Consultant Questions')." "ACTION"
    Write-Log "  2. In 'answer': an option letter, your own words, or: don't know" "ACTION"
    Write-Log "  3. Optional (DECISIONS.md #275): in sheet 'Query History', paste the queries your team runs -- one per row -- each with why it is used" "ACTION"
    Write-Log "  4. Save it, then re-run from the backend folder: .\scripts\run_implementation.ps1 -TenantId $TenantId" "ACTION"
    Write-Log "Pausing run here until the questions are answered (this pause happens in LLM mode too)." "WAIT"
    Exit-Run 0
}

function Invoke-SignoffGate {
    # same behaviour as implementation_runner.run_signoff_gate(): continue only once the business
    # has signed the vocabulary off; otherwise PAUSE (every mode -- the run never signs anything off by itself).
    param([Parameter(Mandatory)][string] $Id)
    # the returned workbook is applied (and fully decided connections published); while waiting a fresh one is
    # written to review_workbooks\vocabulary_signoff.xlsx. Exit 4 = waiting (expected, not an error).
    $rc = Invoke-DockerPython @("signoff.py", "gate", "--tenant-id", $TenantId, "--actor", $Actor,
                                "--workbook", "/app/review_workbooks/vocabulary_signoff.xlsx") -AllowedExitCodes @(4)
    if ($rc -eq 0) {
        Set-StepState -Id $Id -Fields @{ status = "success"; phase = "applied"; finished_at = "now"; last_error = $null } `
            -LogLine "[$Id] The business vocabulary is signed off -- continuing."
        Write-Log "[$Id] The business vocabulary is signed off -- continuing."
        return
    }
    if ($rc -ne 4) { Fail-Step -Id $Id -Reason "checking the sign-off failed (see the message above)" }
    Set-StepState -Id $Id -Fields @{ status = "awaiting_human"; phase = "awaiting_human"; started_at = "now" } `
        -LogLine "[$Id] SIGN-OFF NEEDED: review 'Your Business Vocabulary' and publish each connection." -Level "ACTION"
    Write-Log "[$Id] SIGN-OFF NEEDED -- either:" "ACTION"
    Write-Log "  (a) open 'Your Business Vocabulary' in the app: confirm, edit or reject each item, then 'Sign off and publish' each connection; or" "ACTION"
    Write-Log "  (b) fill in review_workbooks\vocabulary_signoff.xlsx (decision: confirm / reject + a reason) -- returning it is your sign-off." "ACTION"
    Write-Log "  Then re-run from the backend folder:" "ACTION"
    Write-Log "  .\scripts\run_implementation.ps1 -TenantId $TenantId" "ACTION"
    Write-Log "Pausing run here until the vocabulary is signed off (this pause happens in LLM mode too)." "WAIT"
    Exit-Run 0
}

function Invoke-ScriptStep {
    param($State = $null, [Parameter(Mandatory)][string] $Id, [Parameter(Mandatory)][array] $Commands,
          [switch] $HasPostCheck)   # then the post-check, not this function, honours -StopAfter
    # $Commands is an array of arrays -- one python-args array per command in this step, run in order.
    $script:CurrentStep = $Id
    $step = Get-StepState -Id $Id
    if ($step.status -eq "success") { Write-Log "Step '$Id' already completed -- skipping."; if (-not $HasPostCheck) { Stop-IfRequested -Id $Id }; return }
    if ($step.status -eq "success_empty") {
        # still skipped (never auto-retried -- a genuinely empty result CAN be
        # legitimate, own reasoning), but repeats the warning on EVERY resume.
        Write-Log "Step '$Id' is marked done, but its post-check found NOTHING produced last time. Skipping anyway (never auto-retried) -- if this is wrong, run with -ResetStep $Id." "WARN"
        if (-not $HasPostCheck) { Stop-IfRequested -Id $Id }
        return
    }
    if ($step.status -eq "failed" -and -not $Retry) { Stop-OnRecordedFailure -Id $Id -Step $step }
    Set-StepState -Id $Id -Fields @{ status = "in_progress"; started_at = "now"; finished_at = $null } -LogLine "[$Id] started (run_implementation.ps1)."
    foreach ($cmd in $Commands) {
        $rc = Invoke-DockerPython $cmd
        if ($rc -ne 0) { Fail-Step -Id $Id -Reason "command failed: python $($cmd -join ' ')" }
    }
    Set-StepState -Id $Id -Fields @{ status = "success"; finished_at = "now"; last_error = $null } -LogLine "[$Id] complete."
    Write-Log "Step '$Id' complete."
    $script:RanThisPass[$Id] = $true
    if (-not $HasPostCheck) { Stop-IfRequested -Id $Id }
}

function Invoke-PostCheck {
    # check_facts_produced.py exits 2 (never 1 -- still
    # never a hard failure) when it finds nothing; the step is then recorded
    # 'success_empty' instead of staying indistinguishable from 'success'.
    param($State = $null, [Parameter(Mandatory)][string] $StepId, [Parameter(Mandatory)][array] $PyArgs)
    # only for a step that actually ran in THIS pass, the
    # same as implementation_runner.run_script_step(). Running it after a
    # skipped step could re-label that step's recorded result (shared with
    # the UI now) from a run that never executed it.
    if (-not $script:RanThisPass[$StepId]) { Stop-IfRequested -Id $StepId; return }
    $script:CurrentStep = $StepId
    $rc = Invoke-DockerPython $PyArgs
    if ($rc -eq 2) {
        Set-StepState -Id $StepId -Fields @{ status = "success_empty" } `
            -LogLine "*** [$StepId] completed, but its post-check found NOTHING produced. ***" -Level "WARN"
        Write-Log "*** Step '$StepId' completed, but the check above found NOTHING produced. Still recorded as done (never auto-retried) -- re-read the output above before assuming this run is finished. To force it to run again: -ResetStep $StepId ***" "WARN"
    }
    Stop-IfRequested -Id $StepId
}

# ---------------------------------------------------------------------------
# The flow itself -- post-discovery through the Ask MagnifyData smoke
# test. Discovery (flow_controller.py --scope sources
# Steps 0-3) is assumed already done; this script picks up right after
# it, per the request this was built for. Every argument list below is
# a real PowerShell array -- nothing gets string-split.
# ---------------------------------------------------------------------------
try {

Invoke-ReviewStep -State $state -Id "round1_governance_policy" -WorkbookName "round1_governance.xlsx" -GovernancePolicy

# every fact job gates on governed_context_table/_column
# .ai_eligible, and the only other compile in this flow is ai_layer_full --
# AFTER all of them. A fresh or wiped tenant therefore got zero facts of every
# type with every step reporting success. ai_eligible comes from Round
# 1's approvals, so compile right after it. Free: no LLM, no embeddings.
Invoke-ScriptStep -State $state -Id "compile_governed_context" -Commands @(
    , @("update_ai_layer.py", "--tenant-id", $TenantId, "--compile-only")
)

# --yes on every suggest_*.py call below, unconditionally
# (not just in LLM mode). This is NOT the same thing as tenant_metadata.
# llm_mode/sample_data_consent (that governance gate is checked separately,
# inside each script, and declines cleanly with a real message if it's
# off) -- it's each script's OWN interactive "about to spend money on N
# LLM calls, proceed?" confirmation, meant for a human at a real terminal.
# Under `docker compose exec -T` there is no terminal to answer it, so
# without --yes this just hangs (or errors on EOF) on every single run,
# in EITHER mode -- this orchestrator already drives these steps non-
# interactively by design; only the REVIEW checkpoints are meant to ever
# pause for a human, never the generation step itself.
# profiling MUST run before the analytical job below
# build_analytical_candidates() identifies dimensions from
# profiling_results.distinct_count and excludes every column without one.
# wired profiling in for the first time but placed it six steps later,
# so Job 3a produced zero analytical facts on a from-scratch run.
Invoke-ScriptStep -State $state -Id "profiling" -Commands @(
    , @("profiling.py", "--tenant-id", $TenantId)
)

# every join candidate measured (match rate, cardinality, nulls, enforced) -- mirrors the Python runner
Invoke-ScriptStep -State $state -Id "measure_joins" -Commands @(
    , @("find_value_links.py", "find", "--tenant-id", $TenantId)   # proposals from matching values
    , @("join_measurement.py", "--tenant-id", $TenantId)
)

# (order): the consultant understands the business FIRST,
# from discovery + profiling alone; descriptions and everything after are grounded
# in it. A failure stops here with what to fix; unchanged data reuses its answer.
Invoke-ScriptStep -State $state -Id "consultant_understand" -Commands @(
    , @("source_evidence.py", "collect", "--tenant-id", $TenantId)   # evidence first
    , @("evidence_roles.py", "apply", "--tenant-id", $TenantId)      # roles from evidence, no model
    , @("consultant.py", "understand", "--tenant-id", $TenantId, "--yes")
)

# the consultant's questions for the business -- pause until answered, then refine.
Invoke-ReviewStep -State $state -Id "consultant_questions" -WorkbookName "consultant_questions.xlsx" -ConsultantQuestions

# describe the schema BEFORE linking, so the one link pass
# works from real table/column definitions (and embeddings) instead of
# discovery's heuristic one-liners. ai_layer_full later is skip-aware.
Invoke-ScriptStep -State $state -Id "describe_schema" -Commands @(
    , @("update_ai_layer.py", "--tenant-id", $TenantId, "--yes")
)

# (Phase 2 Block 5): the business vocabulary REPLACES the pack linker, the clarification step,
# the per-table suggesters, the reference binder and the rule suggester -- same list as implementation_runner.STEPS.
Invoke-ScriptStep -State $state -Id "draft_vocabulary" -Commands @(
    , @("vocabulary.py", "draft", "--tenant-id", $TenantId, "--yes")
    , @("question_rules.py", "raise", "--tenant-id", $TenantId, "--yes")
)
# waits until the business has signed the vocabulary off (page, workbook or CLI) -- every mode.
Invoke-ReviewStep -State $state -Id "vocabulary_signoff" -WorkbookName "-" -VocabularySignoff

# with data layers, the consultant writes the next ready layer -- mirrors the Python runner
Invoke-ScriptStep -State $state -Id "generate_layers" -Commands @(
    , @("layer_generation.py", "next", "--tenant-id", $TenantId)
)

Invoke-ScriptStep -State $state -Id "analytical_facts" -HasPostCheck -Commands @(
    , @("facts_layer.py", "--tenant-id", $TenantId, "--job", "analytical")
)
Invoke-PostCheck -State $state -StepId "analytical_facts" -PyArgs @("check_facts_produced.py", "--tenant-id", $TenantId)

Invoke-ReviewStep -State $state -Id "round2_glossary_metrics_facts" -WorkbookName "round2_glossary_metrics_facts.xlsx"

Invoke-ScriptStep -State $state -Id "synonym_backfill" -Commands @(
    , @("backfill_glossary_synonyms.py", "--tenant-id", $TenantId)
)

Invoke-ScriptStep -State $state -Id "facts_deterministic" -HasPostCheck -Commands @(
    # profiling.py now runs in its own `profiling` step
    # BEFORE suggest_batch_1 -- `--job analytical` there needs the distinct counts
    # it writes, so running it here was six steps too late. Deliberately NOT
    # repeated here: one real read against the tenant's source per run, not two.
    , @("facts_layer.py", "--tenant-id", $TenantId, "--job", "profile")
    , @("facts_layer.py", "--tenant-id", $TenantId, "--job", "metric")
)
# this is the step whose "already completed
# skipping" was seen sitting next to a genuinely empty intelligence_fact
# table on a real run. Now actively reclassified as "success_empty" when
# the check finds nothing, not just a print that's easy to scroll past.
Invoke-PostCheck -State $state -StepId "facts_deterministic" -PyArgs @("check_facts_produced.py", "--tenant-id", $TenantId)

Invoke-ScriptStep -State $state -Id "ai_layer_full" -Commands @(
    , @("update_ai_layer.py", "--tenant-id", $TenantId, "--yes")
)

# relink_with_descriptions removed -- descriptions now exist before the one link pass.

Invoke-ReviewStep -State $state -Id "round4_ai_descriptions" -WorkbookName "round4_ai_descriptions.xlsx"

Invoke-ScriptStep -State $state -Id "re_embed" -Commands @(
    , @("update_ai_layer.py", "--tenant-id", $TenantId, "--skip-descriptions")
)

# this workspace's own headline questions (the consultant's), not hard-coded ones.
Invoke-ScriptStep -State $state -Id "smoke_test" -HasPostCheck -Commands @(
    , @("smoke_test.py", "--tenant-id", $TenantId)
)
Invoke-PostCheck -State $state -StepId "smoke_test" -PyArgs @("smoke_test.py", "--tenant-id", $TenantId, "--count-only")

Write-Log "Implementation flow complete for tenant '$TenantId' (mode: $Mode)." "ACTION"
Write-RunLog "Implementation flow complete (run_implementation.ps1)." "ACTION"
Write-Log "See $LogFile for the full run history; step progress is on the Run Implementation page (shared database state, DECISIONS.md #232)." "ACTION"

} finally {
    # A thrown error (or Ctrl+C) still releases the shared lock.
    Release-RunLock
}
