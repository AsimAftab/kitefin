param(
  [string]$Location = "centralindia",
  [string]$ResourceGroup = "rg-kitefin",
  [string]$AcrName = "acrpdfxstudio5783",
  [string]$AcrResourceGroup = "rg-pdfx-studio",
  [string]$EnvironmentName = "cae-kitefin",
  [string]$AppName = "ca-kitefin",
  [string]$WebUsername = "admin",
  [string]$WebPassword = "",
  [string]$SessionSecret = "",
  [string]$OpenAiApiKey = ""
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"

if (-not $WebPassword) {
  throw "Please pass -WebPassword '<strong-password>' (or set KITEFIN_WEB_PASSWORD)."
}
if (-not $SessionSecret) {
  $bytes = New-Object byte[] 32
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $SessionSecret = [Convert]::ToBase64String($bytes)
}

Write-Host "Ensuring resource group $ResourceGroup in $Location..."
az group create --name $ResourceGroup --location $Location --only-show-errors | Out-Null

Write-Host "Ensuring ACR admin access & building image in $AcrName..."
az acr update --name $AcrName --resource-group $AcrResourceGroup --admin-enabled true --only-show-errors | Out-Null
$acrLoginServer = (az acr show --name $AcrName --resource-group $AcrResourceGroup --query loginServer -o tsv).Trim()
$acrUsername = (az acr credential show --name $AcrName --resource-group $AcrResourceGroup --query username -o tsv).Trim()
$acrPassword = (az acr credential show --name $AcrName --resource-group $AcrResourceGroup --query "passwords[0].value" -o tsv).Trim()

$tag = (Get-Date -Format "yyyyMMddHHmmss")
$imageRef = "${acrLoginServer}/kitefin:${tag}"
az acr build --registry $AcrName --image "kitefin:${tag}" --image "kitefin:latest" .

Write-Host "Ensuring Azure Container Apps Consumption environment $EnvironmentName..."
$envExists = az containerapp env show --name $EnvironmentName --resource-group $ResourceGroup --query name -o tsv 2>$null
if (-not $envExists) {
  az containerapp env create `
    --name $EnvironmentName `
    --resource-group $ResourceGroup `
    --location $Location `
    --only-show-errors | Out-Null
}

Write-Host "Deploying Container App $AppName (Consumption, scale-to-zero min-replicas=0)..."
$appExists = az containerapp show --name $AppName --resource-group $ResourceGroup --query name -o tsv 2>$null
$envVars = @(
  "PORT=8100",
  "KITEFIN_WEB_USERNAME=$WebUsername",
  "KITEFIN_WEB_PASSWORD=secretref:web-password",
  "KITEFIN_SESSION_SECRET=secretref:session-secret",
  "KITEFIN_COOKIE_SECURE=true",
  "KITEFIN_STORAGE_DIR=/data/kitefin"
)
$secrets = @(
  "web-password=$WebPassword",
  "session-secret=$SessionSecret"
)
if ($OpenAiApiKey) {
  $secrets += "openai-api-key=$OpenAiApiKey"
  $envVars += "OPENAI_API_KEY=secretref:openai-api-key"
}

if (-not $appExists) {
  az containerapp create `
    --name $AppName `
    --resource-group $ResourceGroup `
    --environment $EnvironmentName `
    --image $imageRef `
    --target-port 8100 `
    --ingress external `
    --registry-server $acrLoginServer `
    --registry-username $acrUsername `
    --registry-password $acrPassword `
    --cpu 1.0 `
    --memory 2.0Gi `
    --min-replicas 0 `
    --max-replicas 2 `
    --secrets $secrets `
    --env-vars $envVars `
    --only-show-errors | Out-Null
} else {
  az containerapp secret set --name $AppName --resource-group $ResourceGroup --secrets $secrets --only-show-errors | Out-Null
  az containerapp update `
    --name $AppName `
    --resource-group $ResourceGroup `
    --image $imageRef `
    --min-replicas 0 `
    --max-replicas 2 `
    --set-env-vars $envVars `
    --only-show-errors | Out-Null
}

$fqdn = (az containerapp show --name $AppName --resource-group $ResourceGroup --query "properties.configuration.ingress.fqdn" -o tsv).Trim()
Write-Host "Kitefin deployed! Live URL: https://$fqdn"
