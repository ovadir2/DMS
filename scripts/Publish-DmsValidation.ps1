<#
.SYNOPSIS
    Publishes the DMS validation set into the DMS itself, as controlled documents with a formal revision.

.DESCRIPTION
    The validation of the DMS is a controlled document set like any other, and it belongs where the quality
    documents are: 01_General\Quality\DMS_Validation. This builds the documents from their
    source (docs\validation\*.md) as Word files carrying the rh logo, the document number and the software
    revision, puts them in that folder and releases them, so the revision in force is the one in
    Current_ReadOnly.

    Run again after a change: the software revision in docs\validation\validation.json is the revision of
    the documents, each one becomes the next revision of its own record, and the DMS moves the revision it
    replaces to Obsolete_ReadOnly - the same path every controlled document takes.

    Nothing is written without -Apply.

.PARAMETER ReportsFrom
    Where the executed reports are (default %TEMP%): the newest SQA, IQ, OQ and PQ report each become a
    controlled document of their own beside the protocols. -NoReports publishes only the protocols.

.PARAMETER Approver
    Release through the normal approval workflow, to these approvers, instead of releasing as approved.
    Use it when Quality signs the revision inside the DMS rather than on the document.

.EXAMPLE
    .\scripts\Publish-DmsValidation.ps1
.EXAMPLE
    .\scripts\Publish-DmsValidation.ps1 -Apply
.EXAMPLE
    .\scripts\Publish-DmsValidation.ps1 -Apply -Approver quality@rh.co.il
#>
[CmdletBinding()]
param(
    [string]$Url = '',
    [string]$App = '',
    [string]$Folder = '01_General\Quality\DMS_Validation',
    [string]$Revision = '',
    [string[]]$Approver = @(),
    [string]$ReportsFrom = '',
    [switch]$NoReports,
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
# The register's own words are Hebrew: a console left on the OEM code page prints them as mojibake,
# and a report nobody can read is not evidence.
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
. "$PSScriptRoot\_DmsDefaults.ps1"
if (-not $Url) { $Url = Get-DmsDefault Url }
if (-not $App) { $App = Get-DmsDefault App }       # ...\app\webapi
$Checkout = Split-Path -Parent $App                # the checkout; never $Root, which
                                                   # PowerShell cannot tell from $root,
                                                   # the repository on the file server
$root = Get-DmsEnvValue 'DMS_REPOSITORY_ROOT'
if (-not $root) { throw 'DMS_REPOSITORY_ROOT is not in webapi\.env - run this on the DMS server.' }
$py = Join-Path $App '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py)) { throw "The DMS python was not found: $py" }

$state = Get-Content -LiteralPath (Join-Path $Checkout 'docs\validation\validation.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $Revision) { $Revision = $state.softwareRevision }
if (-not $Revision) { throw 'No software revision in docs\validation\validation.json' }

function Why($err) {
    $text = "$($err.ErrorDetails.Message)"
    if (-not $text.Trim()) { return "$($err.Exception.Message)" }
    $detail = try { ($text | ConvertFrom-Json).detail } catch { $text }
    if ($detail -is [array]) { $detail = ($detail | ForEach-Object { "$($_.msg)" }) -join '; ' }
    if (-not "$detail".Trim()) { return "$($err.Exception.Message)" }
    return "$detail"
}
function Call($method, $path, $body) {
    $u = "$($Url.TrimEnd('/'))$path"
    if ($null -ne $body) {
        return Invoke-RestMethod -Uri $u -Method $method -UseDefaultCredentials -TimeoutSec 300 `
                   -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes(($body | ConvertTo-Json -Depth 6)))
    }
    return Invoke-RestMethod -Uri $u -Method $method -UseDefaultCredentials -TimeoutSec 300
}
function Send-File($path, $where, $extra) {
    # multipart by hand: Windows PowerShell 5.1 has no -Form
    $name = Split-Path -Leaf $path
    $b = [guid]::NewGuid().ToString()
    $nl = "`r`n"
    $head = ''
    $all = @{ folder = $where } + $(if ($extra) { $extra } else { @{} })
    foreach ($k in $all.Keys) { $head += "--$b$nl" + "Content-Disposition: form-data; name=`"$k`"$nl$nl" + "$($all[$k])$nl" }
    $head += ("--$b$nl" + "Content-Disposition: form-data; name=`"file`"; filename=`"$name`"$nl" +
              "Content-Type: application/octet-stream$nl$nl")
    # One stream, not three arrays added together: byte[] + byte[] in PowerShell gives an Object[], which
    # is sent as text and arrives as "Invalid multipart data" - with a .docx, every single time.
    $enc = [Text.Encoding]::UTF8
    $body = New-Object System.IO.MemoryStream
    $pre = $enc.GetBytes($head); $body.Write($pre, 0, $pre.Length)
    $bytes = [IO.File]::ReadAllBytes($path); $body.Write($bytes, 0, $bytes.Length)
    $post = $enc.GetBytes("$nl--$b--$nl"); $body.Write($post, 0, $post.Length)
    return Invoke-RestMethod -Uri "$($Url.TrimEnd('/'))/api/files/upload" -Method POST -UseDefaultCredentials `
               -ContentType "multipart/form-data; boundary=$b" -Body $body.ToArray() -TimeoutSec 300
}

Write-Host "=== The DMS validation set, revision $Revision" -ForegroundColor Cyan
$here = Join-Path $root $Folder
if (-not (Test-Path -LiteralPath $here)) {
    # It is a blueprint folder, so the DMS may make it - and a validation set that stops because one
    # folder is not there yet is a step somebody has to remember instead of a step that happens.
    Write-Host "  $here does not exist yet - asking the DMS to make it" -ForegroundColor DarkGray
    if (-not $Apply) { Write-Host "  (it will be made when you run this with -Apply)" -ForegroundColor DarkGray }
    else {
        $parent = Split-Path $here -Parent
        try { Call POST '/api/folders' @{ parent = $parent; name = (Split-Path $here -Leaf) } | Out-Null }
        catch { throw "the folder $here could not be made: $(Why $_). Run .\scripts\Update-DmsBlueprint.ps1" }
    }
}

$build = Join-Path $env:TEMP ("DMS-Validation-Rev{0}-{1:yyyyMMddHHmm}" -f $Revision, (Get-Date))
Push-Location $App
$was = $ErrorActionPreference
$ErrorActionPreference = 'Continue'        # the builder's own words are the message, not a PowerShell error
try { $made = & $py -m dms_api.validation_docs $build --revision $Revision 2>&1 }
finally { $ErrorActionPreference = $was; Pop-Location }
# ...and the reports of the runs: a protocol without its signed report is half the evidence, and a report
# left in a temp folder is no evidence at all. The newest of each stage is taken.
if ((Get-ChildItem -LiteralPath $build -File -ErrorAction SilentlyContinue).Count -eq 0) {
    throw ("nothing was built in $build. The builder said:`n$(($made | Out-String).Trim())`n`n" +
           "Usually python-docx is not installed in the DMS environment. This puts it there:`n" +
           "  `"$py`" -m pip install -r `"$(Join-Path $App 'requirements.txt')`"")
}
if (-not $NoReports) {
    if (-not $ReportsFrom) { $ReportsFrom = $env:TEMP }
    $stages = [ordered]@{
        'SQA-R' = @{ Mask = 'DMS-SQA *.md'; Title = 'SQA Report' }
        'IQ-R'  = @{ Mask = 'DMS-IQ *.md';  Title = 'IQ Report' }
        'OQ-R'  = @{ Mask = 'DMS-OQ *.md';  Title = 'OQ Report' }
        'PQ-R'  = @{ Mask = 'DMS-PQ *.md';  Title = 'PQ Report' }
    }
    foreach ($id in $stages.Keys) {
        $newest = Get-ChildItem -LiteralPath $ReportsFrom -Filter $stages[$id].Mask -File -ErrorAction SilentlyContinue |
                  Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if (-not $newest) { Write-Host "  no $($stages[$id].Title) in $ReportsFrom yet" -ForegroundColor DarkGray; continue }
        Push-Location $App
        try {
            & $py -m dms_api.validation_docs --one $newest.FullName --out $build --id $id `
                 --title $stages[$id].Title --revision $Revision | Out-Null
        } finally { Pop-Location }
        Write-Host "  $($stages[$id].Title) from $($newest.Name)"
    }
}

$files = @(Get-ChildItem -LiteralPath $build -File | Sort-Object Name)
if (-not $files) {
    throw ("nothing was built in $build, so there is nothing to publish. The builder said: " +
           "$(($made | Out-String).Trim()). Usually python-docx is not installed in the DMS environment - " +
           "`"$py`" -m pip install -r `"$(Join-Path $App 'requirements.txt')`" puts it there.")
}
Write-Host "  $($files.Count) document(s) built in $build"
foreach ($f in $files) { Write-Host "    $($f.Name)" }

# A file left beside Current_ReadOnly is a stray from a run whose release was refused after the upload had
# landed - the DMS moves a released file, it never copies it. They are cleared before anything else, so the
# folder holds the revision in force and nothing else.
$strays = @()
foreach ($f in $files) {
    $here_file = Join-Path $here $f.Name
    $released_file = Join-Path $here (Join-Path 'Current_ReadOnly' $f.Name)
    if ((Test-Path -LiteralPath $here_file) -and (Test-Path -LiteralPath $released_file)) { $strays += $here_file }
}
if ($strays) {
    Write-Host "  $($strays.Count) file(s) left beside Current_ReadOnly by an earlier run" -ForegroundColor DarkGray
    if ($Apply) {
        foreach ($one in $strays) {
            try { Call POST '/api/items/delete' @{ path = $one } | Out-Null; Write-Host "    removed $(Split-Path $one -Leaf)" }
            catch { Write-Host "    $(Split-Path $one -Leaf): $(Why $_)" -ForegroundColor Yellow }
        }
    }
}

$known = @(Call GET '/api/documents' $null)
$plan = @()
foreach ($f in $files) {
    $id = ($f.BaseName -split '_')[0]                       # VAL-001
    # the record of this very document: by the file it points at, not by a title somebody may have changed
    $existing = $known | Where-Object {
        $paths = "$($_.workingUncPath)|$($_.currentUncPath)"
        $paths -like "*\$($f.Name)" -or $paths -like "*\$($f.Name)|*" -or
        (("$($_.title)" -like "$id*") -and $paths -like "*$([regex]::Escape($Folder))*") } | Select-Object -First 1
    $plan += [pscustomobject]@{
        File = $f; Id = $id
        Action = if ($existing) { "new revision of $($existing.documentId) (rev $($existing.currentRevision) -> $Revision)" }
                 else { "first release, revision $Revision" }
        Record = $existing }
}
Write-Host ''
foreach ($p in $plan) { Write-Host ("  {0,-12} {1}" -f $p.Id, $p.Action) }

if (-not $Apply) {
    Write-Host ''
    Write-Host "Nothing was published. Add -Apply to put these in $here." -ForegroundColor Yellow
    Write-Host "Built documents: $build"
    return
}

Write-Host ''
$done = 0; $failed = @()
foreach ($p in $plan) {
    $name = $p.File.Name
    try {
        $up = $null
        if ($p.Record) {
            # the next revision of the same record: the DMS makes the draft, and releasing it moves the
            # revision it replaces to Obsolete_ReadOnly
            $rev = Invoke-RestMethod -Uri "$($Url.TrimEnd('/'))/api/documents/$($p.Record.id)/revise" -Method POST `
                       -UseDefaultCredentials -TimeoutSec 300 -ContentType 'application/x-www-form-urlencoded' `
                       -Body "submit=false"
            $draft = $rev.draft
            Copy-Item -LiteralPath $p.File.FullName -Destination $draft -Force
            $released = Call POST '/api/files/release' @{ paths = @($draft) }
        } else {
            $up = Send-File $p.File.FullName $here @{}
            if ($Approver) {
                Call POST '/api/documents' @{ path = $up.path; title = "$($p.Id) $($p.File.BaseName -replace '^[^_]+_', '' -replace '_Rev\d+$', '' -replace '_', ' ')"
                                              submit = $true; approvers = $Approver } | Out-Null
                Write-Host "  $name submitted to $($Approver -join ', ')"
                $done++
                continue
            }
            $released = Call POST '/api/files/release' @{ paths = @($up.path) }
        }
        $result = @($released.results)[0]
        if (-not $result.ok) {
            # the upload has landed; if it cannot be released it does not stay in the folder
            if ("$($result.error)" -like '*already in Current_ReadOnly*' -and $up) {
                try { Call POST '/api/items/delete' @{ path = $up.path } | Out-Null } catch { }
                throw "$($result.error) - the copy just uploaded was removed, so the folder keeps only the released one"
            }
            throw "$($result.error)"
        }
        Write-Host "  $name released as $($result.documentId)" -ForegroundColor Green
        $done++
    } catch {
        $failed += "$name - $(Why $_)"
        Write-Host "  $name - $(Why $_)" -ForegroundColor Yellow
    }
}

Write-Host ''
Write-Host "$done of $($plan.Count) document(s) published to $here (revision $Revision)." -ForegroundColor $(if ($failed) { 'Yellow' } else { 'Green' })
if ($failed) { $failed | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }; exit 1 }
