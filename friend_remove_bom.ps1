$ErrorActionPreference = 'Stop'

if (!(Test-Path -LiteralPath '.\main.py')) {
    throw 'Open terminal in the canopy folder first: main.py was not found.'
}

$encoding = New-Object System.Text.UTF8Encoding($false)
foreach ($file in @('.\main.py', '.\modules\nft_claim.py')) {
    if (!(Test-Path -LiteralPath $file)) {
        continue
    }

    $path = (Resolve-Path -LiteralPath $file).Path
    $text = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    [System.IO.File]::WriteAllText($path, $text.TrimStart([char]0xFEFF), $encoding)
}

if (Get-Command py -ErrorAction SilentlyContinue) {
    py -3 -m py_compile .\main.py .\modules\nft_claim.py
} else {
    python -m py_compile .\main.py .\modules\nft_claim.py
}

Write-Host 'OK: BOM removed.'
