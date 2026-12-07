[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $SetupArguments
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$SetupScript = Join-Path $ProjectRoot 'setup_device.py'

$PythonCommand = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCommand) {
    $PythonCommand = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $PythonCommand) {
    throw 'Python 3.11 or newer is required. Install Python, then run this script again.'
}

& $PythonCommand.Source $SetupScript @SetupArguments
exit $LASTEXITCODE
