# UAT staff sign-in setup for the DEVELOPMENT Firebase project only. You run it; it changes that project.
#
#   .\uat_staff_setup.ps1 -EnableTotp                 # once: turn on authenticator-app (TOTP) second factor
#   .\uat_staff_setup.ps1 -Email someone@example.com  # per staff login: mark it as staff, print its Firebase uid
#
# Needs: gcloud signed in with access to the project. No passwords or keys are read, stored or printed.
param([string]$Email, [switch]$EnableTotp)
$ErrorActionPreference = 'Stop'
$project = 'ecohomely-dev-4e198'
$token = (gcloud auth print-access-token)
if (-not $token) { throw 'Sign in first: gcloud auth login' }
$headers = @{ Authorization = "Bearer $token"; 'x-goog-user-project' = $project }
$base = "https://identitytoolkit.googleapis.com"

function Send-Json($method, $url, $body) {
    Invoke-RestMethod -Method $method -Uri $url -Headers $headers -ContentType 'application/json' -Body ($body | ConvertTo-Json -Depth 6)
}

if ($EnableTotp) {
    $null = Send-Json 'Patch' "$base/admin/v2/projects/$project/config?updateMask=mfa.providerConfigs" @{
        mfa = @{ providerConfigs = @(@{ state = 'ENABLED'; totpProviderConfig = @{ adjacentIntervals = 1 } }) } }
    Write-Host "Authenticator-app sign-in is on for $project."
}

if ($Email) {
    $found = Send-Json 'Post' "$base/v1/projects/$project/accounts:lookup" @{ email = @($Email) }
    if (-not $found.users) { throw "No user with that e-mail. Add it first: Firebase console, Authentication, Users, Add user." }
    $uid = $found.users[0].localId
    # The backend accepts staff tokens only with these claims. A verified e-mail is needed to enrol the authenticator.
    $null = Send-Json 'Post' "$base/v1/projects/$project/accounts:update" @{
        localId = $uid; emailVerified = $true; customAttributes = '{"eh_v":1,"eh_role":"staff"}' }
    Write-Host "Staff login ready. Firebase uid: $uid"
}
