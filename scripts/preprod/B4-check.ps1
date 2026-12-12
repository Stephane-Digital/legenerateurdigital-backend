# Run locally from Windows PowerShell. No clipboard access or transcript.
& {
    $ErrorActionPreference = 'Stop'
    $VerbosePreference = 'SilentlyContinue'
    $DebugPreference = 'SilentlyContinue'
    $headers = @{}
    $secret = Read-Host 'LGD_PREPROD_ACCESS_KEY (masquee)' -AsSecureString
    try {
        $headers['X-LGD-Preprod-Key'] = [System.Net.NetworkCredential]::new('', $secret).Password
        if ($headers['X-LGD-Preprod-Key'] -cnotmatch '^[a-zA-Z0-9_-]{48,256}$') { throw 'Cle invalide' }
        $entry = Read-Host 'IP publique connue de ce reseau (Entree pour ignorer)'
        if ($entry) {
            $ip = [System.Net.IPAddress]::Parse($entry.Trim())
            if ($ip.IsIPv4MappedToIPv6) { $ip = $ip.MapToIPv4() }
            $nonce = [guid]::NewGuid().ToString('N')
            $bytes = [System.Text.Encoding]::ASCII.GetBytes($nonce + '|' + $ip.ToString().ToLowerInvariant())
            $sha = [System.Security.Cryptography.SHA256]::Create()
            try {
                $headers['X-LGD-B4-Nonce'] = $nonce
                $headers['X-LGD-B4-Digest'] = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
            } finally { $sha.Dispose() }
        }
        $result = Invoke-RestMethod -Uri 'https://lgd-trial-shield-backend-test.onrender.com/health' -Method Get -Headers $headers -MaximumRedirection 0 -TimeoutSec 120
        if ($result.environment -ne 'test' -or -not $result.b4) { throw 'Diagnostic indisponible' }
        $result.b4 | ConvertTo-Json -Depth 3
    } catch {
        Write-Warning 'Diagnostic indisponible. Verifier le mode B4, le service de test et la cle localement.'
    } finally {
        $headers.Clear()
        $secret.Dispose()
    }
}
