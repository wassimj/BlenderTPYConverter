$ErrorActionPreference = 'Stop'
$repository = 'wassimj/BlenderTPYConverter'
$project = 'C:\Users\sarwj\OneDrive - Cardiff University\Blender_TPY\BlenderTPYConverter'
$archive = Join-Path $project 'dist\TPY-Converter-0.3.3.zip'

function Invoke-GhProbe {
    param([string[]] $Arguments)
    $start = [System.Diagnostics.ProcessStartInfo]::new()
    $start.FileName = (Get-Command gh.exe -ErrorAction Stop).Source
    $start.UseShellExecute = $false
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    # These probe arguments are fixed tokens without spaces; Arguments works in Windows PowerShell 5.1.
    $start.Arguments = $Arguments -join ' '
    $process = [System.Diagnostics.Process]::Start($start)
    $output = $process.StandardOutput.ReadToEnd()
    $errors = $process.StandardError.ReadToEnd()
    $process.WaitForExit()
    return [pscustomobject]@{ ExitCode = $process.ExitCode; Message = ($errors + $output).Trim() }
}

Set-Location -LiteralPath $project
if (-not (Test-Path -LiteralPath $archive)) {
    throw "The release ZIP is missing: $archive"
}

$auth = Invoke-GhProbe -Arguments @('auth', 'status')
if ($auth.ExitCode -ne 0) {
    throw "GitHub authentication is unavailable. Run gh auth login and retry. $($auth.Message)"
}

$repoCheck = Invoke-GhProbe -Arguments @('repo', 'view', $repository)
if ($repoCheck.ExitCode -ne 0) {
    if ($repoCheck.Message -notmatch '(?i)(could not resolve to a repository|not found|404)') {
        throw "Could not check the GitHub repository: $($repoCheck.Message)"
    }
    & gh repo create $repository --public --description 'TPY Converter for Blender: editable TopologicPy geometry and best-effort TPY export'
    if ($LASTEXITCODE -ne 0) { throw 'GitHub repository creation failed.' }
}

& git fetch origin main
if ($LASTEXITCODE -ne 0) { throw 'Git fetch failed.' }

# The remote README edits are already included locally; retain that wording if Git reports an overlap.
& git merge --no-edit -X ours origin/main
if ($LASTEXITCODE -ne 0) { throw 'Git merge failed. Resolve the reported conflict before publishing.' }

& git push -u origin main
if ($LASTEXITCODE -ne 0) { throw 'Git push failed.' }

$releaseCheck = Invoke-GhProbe -Arguments @('release', 'view', 'v0.3.3', '--repo', $repository)
if ($releaseCheck.ExitCode -ne 0) {
    if ($releaseCheck.Message -notmatch '(?i)(not found|404)') {
        throw "Could not check the GitHub release: $($releaseCheck.Message)"
    }
    & gh release create v0.3.3 $archive --repo $repository --title 'TPY Converter 0.3.3' --notes 'Export one or several selected Blender meshes to TPY. Closed manifold components become Cells, open components become Shells, and multiple components form a Cluster. Install the attached ZIP through Blender Get Extensions > Install from Disk.'
    if ($LASTEXITCODE -ne 0) { throw 'The source was pushed, but the release could not be created.' }
}

Write-Host "Published https://github.com/$repository"
