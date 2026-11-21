$ErrorActionPreference = 'Stop'
$repository = 'wassimj/BlenderTPYConverter'
$project = 'C:\Users\sarwj\OneDrive - Cardiff University\Blender_TPY\BlenderTPYConverter'
$archive = Join-Path $project 'dist\TPY-Converter-0.3.2.zip'

Set-Location -LiteralPath $project
if (-not (Test-Path -LiteralPath $archive)) {
    throw "The release ZIP is missing: $archive"
}

& gh auth status
if ($LASTEXITCODE -ne 0) {
    throw 'GitHub authentication is unavailable. Run gh auth login and retry this script.'
}

& gh repo view $repository *> $null
if ($LASTEXITCODE -ne 0) {
    & gh repo create $repository --public --description 'TPY Converter for Blender: editable TopologicPy geometry and best-effort TPY export'
    if ($LASTEXITCODE -ne 0) { throw 'GitHub repository creation failed.' }
}

& git push -u origin main
if ($LASTEXITCODE -ne 0) { throw 'Git push failed.' }

& gh release view v0.3.2 --repo $repository *> $null
if ($LASTEXITCODE -ne 0) {
    & gh release create v0.3.2 $archive --repo $repository --title 'TPY Converter 0.3.2' --notes 'Initial LGPL v3.0 release. Install the attached ZIP through Blender Get Extensions > Install from Disk. Configure the external TopologicPy Python executable in add-on preferences.'
    if ($LASTEXITCODE -ne 0) { throw 'The source was pushed, but the release could not be created.' }
}

Write-Host "Published https://github.com/$repository"
