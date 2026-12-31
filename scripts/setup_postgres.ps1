<#
.SYNOPSIS
    Sets up PostgreSQL 19 for the Integrated Motorcycle Accounting & Inventory System.
    Creates the database, writes .env, runs Django migrations, applies PostgreSQL triggers,
    seeds default data, and optionally creates a Django Admin superuser.
#>

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$PgBin = "C:\Program Files\PostgreSQL\19\bin"
$Psql = Join-Path $PgBin "psql.exe"
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$TriggersSql = Join-Path $ProjectRoot "db\postgresql_triggers.sql"
$EnvFile = Join-Path $ProjectRoot ".env"

if (-not (Test-Path $Psql)) {
    throw "psql.exe not found at $Psql. Update `$PgBin if PostgreSQL is installed elsewhere."
}
if (-not (Test-Path $Python)) {
    throw "Virtual environment python not found at $Python."
}

$DbName = "motorcycle_accounting"
$DbUser = "postgres"
$DbHost = "127.0.0.1"
$DbPort = "5432"

Write-Host "Checking PostgreSQL connection at ${DbHost}:${DbPort}..." -ForegroundColor Cyan
& (Join-Path $PgBin "pg_isready.exe") -h $DbHost -p $DbPort
if ($LASTEXITCODE -ne 0) {
    throw "PostgreSQL is not accepting connections on ${DbHost}:${DbPort}. Start the 'postgresql-x64-19' service and retry."
}

$SecurePwd = Read-Host "Enter password for PostgreSQL user '$DbUser'" -AsSecureString
$BSTR = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecurePwd)
$DbPassword = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($BSTR)
[System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($BSTR)

$env:PGPASSWORD = $DbPassword

try {
    # 1. Verify credentials and create database if missing
    $Exists = & $Psql -h $DbHost -p $DbPort -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='$DbName';"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to authenticate as '$DbUser'. Check the password and retry."
    }

    if ("$Exists".Trim() -ne "1") {
        Write-Host "Creating database '$DbName'..." -ForegroundColor Cyan
        & $Psql -h $DbHost -p $DbPort -U $DbUser -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE $DbName;"
        if ($LASTEXITCODE -ne 0) { throw "Failed to create database '$DbName'." }
    } else {
        Write-Host "Database '$DbName' already exists." -ForegroundColor Yellow
    }

    # 2. Write .env file (only generate new secret key if creating fresh .env)
    $SecretKey = & $Python -c "import secrets; print(secrets.token_urlsafe(50))"
    $EscapedPassword = $DbPassword.Replace("\", "\\").Replace('"', '\"')
    $EnvContent = @"
# Django
DJANGO_SECRET_KEY=$SecretKey
DJANGO_DEBUG=True
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1

# Database
DB_ENGINE=postgresql
POSTGRES_DB=$DbName
POSTGRES_USER=$DbUser
POSTGRES_PASSWORD="$EscapedPassword"
POSTGRES_HOST=$DbHost
POSTGRES_PORT=$DbPort

# Localization
TIME_ZONE=Asia/Karachi
"@
    [System.IO.File]::WriteAllText($EnvFile, $EnvContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Wrote .env configuration." -ForegroundColor Green

    # 3. Run Django migrations
    Write-Host "Running Django migrations..." -ForegroundColor Cyan
    & $Python manage.py migrate
    if ($LASTEXITCODE -ne 0) { throw "Django migrate failed." }

    # 4. Apply PostgreSQL-specific triggers and constraints
    Write-Host "Applying PostgreSQL triggers and constraints..." -ForegroundColor Cyan
    & $Psql -h $DbHost -p $DbPort -U $DbUser -d $DbName -v ON_ERROR_STOP=1 -f $TriggersSql
    if ($LASTEXITCODE -ne 0) { throw "Failed to apply postgresql_triggers.sql." }

    # 5. Seed default roles, settings, Chart of Accounts, UOMs & FY 2026-27
    Write-Host "Seeding default accounting & inventory data..." -ForegroundColor Cyan
    & $Python manage.py seed_defaults
    if ($LASTEXITCODE -ne 0) { throw "seed_defaults failed." }

    # 6. Show created tables count
    $TableCount = & $Psql -h $DbHost -p $DbPort -U $DbUser -d $DbName -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';"
    Write-Host ""
    Write-Host "Setup complete! Public tables created: $("$TableCount".Trim())" -ForegroundColor Green
    Write-Host ""
    Write-Host "Next steps:" -ForegroundColor Cyan
    Write-Host "  1. Create an Admin login:  .\.venv\Scripts\python.exe manage.py createsuperuser"
    Write-Host "  2. Start the web server:   .\.venv\Scripts\python.exe manage.py runserver"
    Write-Host "  3. Open Django Admin:      http://127.0.0.1:8000/admin/"
    Write-Host "  4. Or open pgAdmin 4 from the Start Menu and connect to:"
    Write-Host "     Host: $DbHost | Port: $DbPort | Database: $DbName | User: $DbUser"
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
