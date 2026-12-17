$ErrorActionPreference = 'Stop'

if (!(Test-Path -LiteralPath '.\main.py') -or !(Test-Path -LiteralPath '.\modules\nft_claim.py')) {
    throw 'Open terminal in the canopy folder first: the folder must contain main.py and modules\nft_claim.py'
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )

    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($resolved, $Content.TrimStart([char]0xFEFF), $encoding)
}

$mainPath = '.\main.py'
$main = Get-Content -LiteralPath $mainPath -Raw -Encoding UTF8
$oldMain = '                    claim_rule_id = wallet.get("claim_rule_id", settings.default_claim_rule_id)'
$newMain = @'
                    claim_rule_id = str(
                        wallet.get("claim_rule_id")
                        or settings.default_claim_rule_id
                        or ""
                    ).strip()
'@.TrimEnd()
if ($main.Contains($oldMain)) {
    $main = $main.Replace($oldMain, $newMain)
} elseif ($main -notmatch 'claim_rule_id = str\(\s*\r?\n\s*wallet\.get\("claim_rule_id"\)\s*\r?\n\s*or settings\.default_claim_rule_id') {
    throw 'main.py: claim_rule_id block was not found. Check that this is the correct Canopy version.'
}
Write-Utf8NoBom -Path $mainPath -Content $main

$nftPath = '.\modules\nft_claim.py'
$nft = Get-Content -LiteralPath $nftPath -Raw -Encoding UTF8
$oldContract = '    normalized_contract = to_checksum_address(contract_id)'
$newContract = @'
    normalized_contract_api = _normalize_hex(str(contract_id or "").strip()).lower()
    normalized_contract_chain = to_checksum_address(normalized_contract_api)
'@.TrimEnd()
if ($nft.Contains($oldContract)) {
    $nft = $nft.Replace($oldContract, $newContract)
} elseif ($nft -notmatch 'normalized_contract_api\s*=\s*_normalize_hex') {
    throw 'nft_claim.py: contract normalization block was not found.'
}
$nft = $nft.Replace('contractId={normalized_contract}', 'contractId={normalized_contract_api}')
$nft = $nft.Replace('"contractId": normalized_contract,', '"contractId": normalized_contract_api,')
$nft = $nft.Replace('"to": normalized_contract,', '"to": normalized_contract_chain,')

$oldMintBlock = @'
        expected_statuses=(200, 202),
    )
    mint_start_payload = mint_start.json_data or {}
    status_id = str(mint_start_payload.get("mintingContractAssetMintStatusId") or "").strip()
    if not status_id:
        raise NftClaimError(f"mint start did not return status id: {mint_start.text[:300]}")
'@
$newMintBlock = @'
        expected_statuses=(200, 202, 400),
    )
    mint_start_payload = mint_start.json_data or {}
    if mint_start.status not in {200, 202}:
        error_message = str(
            mint_start_payload.get("error")
            or mint_start_payload.get("errorMessage")
            or mint_start.text[:300]
        )
        if "no snag minting asset found" in error_message.lower():
            return {
                "ok": False,
                "skipped": True,
                "message": (
                    f"{error_message}; contract_id={normalized_contract_api}"
                ),
            }
        raise NftClaimError(f"mint start failed: {error_message}")

    status_id = str(mint_start_payload.get("mintingContractAssetMintStatusId") or "").strip()
    if not status_id:
        pending_message = " ".join(
            str(mint_start_payload.get(key) or "").strip()
            for key in ("title", "message")
            if mint_start_payload.get(key)
        ).strip()
        if "still processing" in pending_message.lower():
            return {
                "ok": False,
                "skipped": True,
                "message": pending_message,
            }
        raise NftClaimError(f"mint start did not return status id: {mint_start.text[:300]}")
'@
if ($nft.Contains($oldMintBlock)) {
    $nft = $nft.Replace($oldMintBlock, $newMintBlock)
} elseif ($nft -notmatch 'expected_statuses=\(200, 202, 400\)') {
    throw 'nft_claim.py: mint response block was not found.'
}
Write-Utf8NoBom -Path $nftPath -Content $nft

if (Get-Command py -ErrorAction SilentlyContinue) {
    py -3 -m py_compile .\main.py .\modules\nft_claim.py
} else {
    python -m py_compile .\main.py .\modules\nft_claim.py
}

Write-Host 'OK: Canopy friend fix applied.'
